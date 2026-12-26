################################################################################
#
# search/views.py
#
# The API interface for doing things related to searches plus major internal
# support routines for searching:
#
#    Format: __api/normalizeinput.json
#    Format: __api/stringsearchchoices/<slug>.json
#
################################################################################

"""The search API, and the routines that turn a search URL into SQL.

`url_to_search_params` parses a request's query string into the `(selections,
extras)` pair the rest of the search path works in, and `construct_query_string`
renders that pair as a SELECT through `opus_app.apps.tools.sql_builder`.
`get_search_id` registers the search in ``user_searches`` and builds its ordered results
into ``search_results`` once, which the results, metadata and cart views then join as
`sql_builder.search_results_source`.
"""

from __future__ import annotations

import contextlib
import copy
import functools
import hashlib
import json
import logging
import re
import time
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, overload

# This is used instead of "re" because it's closer to ICU's regular-expression syntax,
# which a string search's regular expression is written in.
import regex
from django.conf import settings
from django.core.cache import cache
from django.db import DatabaseError, connection, transaction
from django.db.utils import IntegrityError
from django.http import Http404, HttpResponseServerError
from django.utils import timezone

from opus_app.apps.paraminfo.models import ParamInfo
from opus_app.apps.search.models import UserSearches
from opus_app.apps.tools import import_constants, sql_builder, sql_dialect, sql_text
from opus_app.apps.tools.app_utils import (
    Http400Error,
    api_view,
    get_reqno,
    http400_bad_limit,
    http400_bad_or_missing_reqno,
    http400_search_params_invalid,
    http400_unknown_slug,
    http404_no_request,
    http500_database_error,
    http500_search_cache_failed,
    json_response,
    mult_alias,
    sort_dictionary,
    strip_numeric_suffix,
)
from opus_app.apps.tools.db_utils import (
    is_ascii_column,
    is_deadlock_error,
    is_lock_timeout_error,
    is_text_column,
    is_text_search_column,
    resolve_category,
)
from opus_app.apps.tools.icu_regex import UnsupportedPatternError, may_tell_case_apart

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from django.http import HttpRequest, HttpResponse

from opus_support import (
    convert_from_default_unit,
    convert_to_default_unit,
    format_unit_value,
    get_default_unit,
    get_valid_units,
    parse_form_type,
    parse_unit_value,
)

log = logging.getLogger(__name__)

# How many regular expressions the server accepted each process remembers.
_REGEX_CACHE_SIZE = 1024

# The most a highlighting pattern may cost to compile, in units of _compile_units. The
# regex module compiles a counted repeat by writing out at most as many copies of what it
# repeats as the repeat's minimum, and with sets weighted by _HIGHLIGHT_ATOM_WEIGHT no
# construct costs more than about a kilobyte per unit, so compiling holds at most about
# this many kilobytes.
_HIGHLIGHT_COMPILE_LIMIT = 100_000

# How many units one expensive atom counts for beyond its characters. A character set may
# be written out in full, at up to some forty kilobytes a copy; each "[", and each "\p"
# and "\P", counts as one such atom.
_HIGHLIGHT_ATOM_WEIGHT = 100

# A counted repeat ({n}, {n,} or {n,m}, and {,m}), read from a pattern's text, with its
# minimum as the first group. An escaped brace, or one in a set, is read as a repeat too.
_COUNTED_REPEAT = re.compile(r'\{([0-9]*)(?:,[0-9]*)?\}')

# Where an expensive atom may start: a set, or a property.
_EXPENSIVE_ATOM = re.compile(r'\[|\\[pP]')

# Inline flags that name verbose mode, in which a counted repeat's numbers may hold
# whitespace and comments that _COUNTED_REPEAT does not read: "(?" and flag characters up
# to an "x". The characters before the "x" exclude it, so the scan is linear in the text.
_VERBOSE_FLAGS = re.compile(r'\(\?[0-9A-Za-wyz^-]*x')

# How many rows a search's build writes before the planner's statistics of
# search_results.search_id are refreshed after it
# (sql_dialect.SQLDialect.refresh_planner_statistics). Under it the planner's
# expectation of almost no rows costs little; the refresh costs a sample of the table.
_STATISTICS_REFRESH_ROWS = 50_000


################################################################################
#
# API INTERFACES
#
################################################################################


@api_view
def api_normalize_input(request: HttpRequest) -> HttpResponse:
    """Validate and normalize slug values.

    This is a PRIVATE API.

    For each searchable slug, check its value to see if it can be parsed.
    If it can be, return a normalized value by parsing it and then un-parsing
    it. If it can't be, return false.

    ::

        Format: __api/normalizeinput.json
        Arguments: reqno=<N>
                   Normal search arguments

    Returned JSON is of the format:
        {"slug1": "normalizedval1", "slug2": "normalizedval2",
         "reqno": N}
    """
    if not request or request.GET is None or request.META is None:
        raise Http404(http404_no_request('/__api/normalizeinput.json'))
    (selections, _extras) = url_to_search_params(
        request.GET, allow_errors=True, return_slugs=True, pretty_results=True
    )
    if selections is None:
        log.error(
            'api_normalize_input: Could not find selections for' + ' request %r', str(request.GET)
        )
        raise Http400Error(http400_search_params_invalid(request))

    reqno = get_reqno(request)
    if reqno is None:
        log.error('api_normalize_input: Missing or badly formatted reqno')
        raise Http400Error(http400_bad_or_missing_reqno(request))
    selections['reqno'] = reqno

    return json_response(selections)


@api_view
def api_string_search_choices(request: HttpRequest, slug: str, *, api_code: int) -> HttpResponse:
    """Return valid choices for a string search given other search criteria.

    This is a PRIVATE API.

    Return all valid choices for a given string search slug given the partial
    search value entered for that slug, its q-type, and the remainder of the
    normal search parameters.

    ::

        Format: __api/stringsearchchoices/<slug>.json
        Arguments: limit=<N>
                   reqno=<N>
                   Normal search arguments

    Returned JSON is of the format:
        {"choices": ["choice1", "choice2"],
         "full_search": true/false,
         "truncated_results": true/false,
         "reqno": N}

    The portion of each choice selected by the partial search is highlighted
    with <b>...</b>, unless highlighting runs out of its time
    (`_highlighted_choices`), when no choice is.

    full_search is true if the search was so large that it either exceeded the
    query timeout or the maximum count allowed, thus requiring the results
    to be on the entire database. full_search is false if the search was
    performed restricted to the user's other constraints.

    truncated_results is true if the the number of results exceeded the
    specified limit. Only the limit number will be returned.
    """
    if not request or request.GET is None or request.META is None:
        raise Http404(http404_no_request(f'/__api/stringsearchchoices/{slug}.json'))

    reqno = get_reqno(request)
    if reqno is None:
        log.error('api_string_search_choices: Missing or badly formatted reqno')
        raise Http400Error(http400_bad_or_missing_reqno(request))

    param_info = get_param_info_by_slug(slug, 'search')
    if not param_info:
        log.error('api_string_search_choices: unknown slug "%r"', slug)
        raise Http400Error(http400_unknown_slug(slug, request))

    param_qualified_name = param_info.param_qualified_name()
    param_category = param_info.category_name
    param_name = param_info.name

    # obs_general.opus_id is shown to the user in the obs_pds table
    # but searched from the obs_general table. Thus we have to switch the
    # table here to find the parameter and qtype below.
    if param_qualified_name == 'obs_pds.opus_id':
        param_qualified_name = 'obs_general.opus_id'
        param_category = 'obs_general'
        param_name = 'opus_id'

    # We'd really rather not have to use allow_regex_errors here,
    # but the front end will send us search strings with bad regex
    # in the current input field due to the way autocomplete is timed
    # relative to input validation. Note that we'll delete this bad
    # search term later and catch the bad regex below.
    (selections, extras) = url_to_search_params(request.GET, allow_regex_errors=True)
    if selections is None:
        log.error(
            'api_string_search_choices: Could not find selections for' + ' request %r',
            str(request.GET),
        )
        raise Http400Error(http400_search_params_invalid(request))
    # url_to_search_params returns both dictionaries or neither.
    assert extras is not None

    if param_qualified_name not in selections:
        selections[param_qualified_name] = ['']

    query_qtype_list = []
    query_qtype = 'contains'
    qtypes = extras['qtypes']
    if param_qualified_name in qtypes:
        query_qtype_list = qtypes[param_qualified_name]
        # We convert "matches" to "contains" because when someone is doing a
        # "match" search we still want to give string matches even when they've
        # only entered part of the string.
        if query_qtype_list == ['matches']:
            query_qtype_list = ['contains']
        query_qtype = query_qtype_list[0]
        del qtypes[param_qualified_name]

    # Must do this here before deleting the slug from selections below
    like_query, like_params = get_string_query(selections, param_qualified_name, query_qtype_list)
    if like_query is None:
        # This is usually caused by a bad regex
        result = {'choices': [], 'full_search': True, 'truncated_results': False}
        result['reqno'] = reqno
        return json_response(result)

    partial_query = selections[param_qualified_name][0]
    # A regular expression may tell apart spellings of a value that the brand's text
    # comparison finds equal, which a brand testing the match on one spelling must know.
    match_ignores_case = not any(
        qtype == 'regex' and may_tell_case_apart(value)
        for qtype, value in zip(query_qtype_list, selections[param_qualified_name], strict=False)
    )
    del selections[param_qualified_name]

    search = get_search_results(selections, extras, api_code=api_code)
    if search is None:  # pragma: no cover - internal or database failure
        log.error(
            'api_string_search_choices: get_search_results failed '
            + '*** Selections %r *** Extras %r',
            str(selections),
            str(extras),
        )
        return HttpResponseServerError(http500_search_cache_failed(request))

    limit = request.GET.get('limit', settings.DEFAULT_STRINGCHOICE_LIMIT)
    try:
        limit = int(limit)
    except ValueError as err:
        log.error('api_string_search_choices: Bad limit for' + ' request %r', str(request.GET))
        raise Http400Error(http400_bad_limit(limit, request)) from err

    if limit < 1 or limit > settings.SQL_MAX_LIMIT:
        log.error('api_string_search_choices: Bad limit for' + ' request %r', str(request.GET))
        raise Http400Error(http400_bad_limit(limit, request))

    # Is this result already cached?
    cache_key = string_choices_cache_key(
        param_qualified_name, partial_query, search.search_id, query_qtype, limit
    )
    cached_val = cache.get(cache_key)
    if cached_val is not None:
        cached_val['reqno'] = reqno
        return json_response(cached_val)

    # A surface geometry body's category is the body's rows of a table every body shares,
    # read under the category's name; each statement keeps to those rows.
    category = resolve_category(param_category)
    cursor = connection.cursor()
    dialect = sql_dialect.current()

    final_results: list[Any] | None = None
    truncated_results = False

    # A search with too many results makes the join to them slow enough to spoil the
    # autocompletion, so the choices then come from every observation instead.
    do_simple_search = search.result_count >= settings.STRINGCHOICE_FULL_SEARCH_COUNT_THRESHOLD

    # The choices meet the partial query, and keep to the category's rows.
    match = None
    if partial_query:
        # get_string_query returns both halves together or neither, and the
        # None case returned above.
        assert like_params is not None
        match = sql_builder.Expr(like_query, like_params)
    target = category.target_condition()
    conditions = [] if target is None else [target]
    # A prefix is a range of the column's index, which a brand may seek to.
    prefix = bool(query_qtype_list) and all(qtype == 'begins' for qtype in query_qtype_list)
    # The column need not be a string field's: any field's choices may be asked for.
    text = is_text_search_column(
        category.table, param_name, parse_form_type(param_info.form_type)[0]
    )
    # A choice read from a column the model declares as text is a string.
    declared_text = is_text_column(category.table, param_name)
    nullable = category.model._meta.get_field(param_name).null
    # A brand may step through an index from one value to the next only where one leads
    # with the column in the order its statement reads.
    upper_indexed = dialect.column_leads_upper_index(
        connection, category.table, param_name, nulls_first=nullable
    )

    if not do_simple_search:
        max_time = settings.STRINGCHOICE_FULL_SEARCH_TIME_THRESHOLD
        # The search's results are an INNER JOIN because we only want opus_ids
        # that appear in them to cause result rows. The join is on
        # obs_general_id in practice: there are currently no string fields in
        # obs_general, so param_category is never obs_general here.
        from_source = sql_builder.FromSource(category.source).add_join(
            'INNER',
            sql_builder.search_results_source(search.search_id),
            search_results_join_condition(param_category),
        )
        sql, sql_params = sql_text.distinct_values(
            param_name,
            from_source,
            param_category,
            conditions,
            match,
            prefix=prefix,
            limit=limit + 1,
            max_execution_time=max_time,
            text=text,
            declared_text=declared_text,
            nullable=nullable,
            upper_indexed=upper_indexed,
            match_ignores_case=match_ignores_case,
        )

        try:
            with dialect.time_limit(cursor, max_time):
                cursor.execute(sql, tuple(sql_params))
        except DatabaseError as e:
            if not dialect.is_time_limit_error(e):  # pragma: no cover -
                # database error
                log.exception('api_string_search_choices: "%r" failed', sql)
                return HttpResponseServerError(http500_database_error(request))
            do_simple_search = True

    if do_simple_search:
        # Same thing but no join to the search's results
        # This will give more results than we really want, but will be much
        # faster
        max_time = settings.STRINGCHOICE_FULL_SEARCH_TIME_THRESHOLD2
        # Every stored value, as the mult choices list theirs: a value only a pending
        # generation holds is suggested before its switch, and one only a retired
        # generation holds until the purge. A join to the obs_general view would cost the
        # column's skip scan.
        sql, sql_params = sql_text.distinct_values(
            param_name,
            sql_builder.FromSource(category.source),
            param_category,
            conditions,
            match,
            prefix=prefix,
            limit=limit + 1,
            max_execution_time=max_time,
            text=text,
            declared_text=declared_text,
            nullable=nullable,
            upper_indexed=upper_indexed,
            match_ignores_case=match_ignores_case,
        )

        try:
            with dialect.time_limit(cursor, max_time):
                cursor.execute(sql, tuple(sql_params))
        except DatabaseError as e:  # pragma: no cover - database error
            if not dialect.is_time_limit_error(e):  # pragma: no cover -
                # database error
                log.exception('api_string_search_choices: "%r" failed', sql)
                return HttpResponseServerError(http500_database_error(request))
            final_results = []

    if final_results is None:  # pragma: no cover - can't trigger during testing
        # This is always true except when BOTH queries time out
        final_results = []
        more = True
        while more:
            part_results = cursor.fetchall()
            final_results += part_results
            more = cursor.nextset()

        final_results = [x[0] for x in final_results]
        if partial_query:
            final_results = _highlighted_choices(final_results, partial_query, query_qtype)

    if len(final_results) > limit:
        final_results = final_results[:limit]
        truncated_results = True

    result = {
        'choices': final_results,
        'full_search': do_simple_search,
        'truncated_results': truncated_results,
    }
    cache.set(cache_key, result)
    result['reqno'] = reqno
    return json_response(result)


def _highlighted_choices(choices: list[Any], partial_query: str, qtype: str) -> list[Any]:
    """Return the choices with the text the partial query matches in each marked by <b>.

    The query is read as a pattern of the ``regex`` module, ignoring case, when the query
    type is ``regex``, and as literal text otherwise; each match becomes ``<b>match</b>``.
    Highlighting is cosmetic, so it never fails the request: the choices are returned as
    they were given, every one of them, when the pattern does not compile, when a choice
    cannot be matched, or when compiling and matching take longer than
    ``settings.STRINGCHOICE_HIGHLIGHT_TIME_LIMIT`` milliseconds. That time is one budget
    for the pattern and every choice together, so the number of choices does not
    multiply it. Compiling cannot be stopped once begun, so a pattern that may cost more
    than `_HIGHLIGHT_COMPILE_LIMIT` units to compile (`_compile_units`), or whose cost the
    scan cannot bound, is not compiled at all, and the choices are returned as they were
    given. Nothing of the pattern is kept past the call: it is compiled uncached, and the
    ``regex`` module's cache, which nothing else in the application uses, is purged of
    its note of the pattern's text.

    Parameters:
        choices: The choices the database returned.
        partial_query: What the caller typed, which is not empty.
        qtype: The query type the choices were matched by.

    Returns:
        Every choice highlighted, or the choices as they were given.
    """
    pattern_text = partial_query if qtype == 'regex' else re.escape(partial_query)
    units = _compile_units(pattern_text)
    if units is None or units > _HIGHLIGHT_COMPILE_LIMIT:
        return choices
    deadline = time.monotonic() + settings.STRINGCHOICE_HIGHLIGHT_TIME_LIMIT / 1000
    try:
        pattern = regex.compile(
            f'({pattern_text})', regex.IGNORECASE | regex.V1, cache_pattern=False
        )
        highlighted = []
        for choice in choices:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return choices
            # A match the time left cuts short raises TimeoutError.
            highlighted.append(pattern.sub('<b>\\1</b>', choice, timeout=remaining))
        return highlighted
    except Exception:
        # The database accepted the pattern, which may still be one the regex module
        # refuses or takes too long over; the choices themselves are unaffected.
        return choices
    finally:
        # The module notes every pattern text it compiles, kept or not, and drops the
        # notes only as its cache of kept patterns fills, which it never does here.
        regex.purge()


def _compile_units(pattern_text: str) -> int | None:
    """Return how much a pattern may cost to compile, in units, or None if it is unbounded.

    The pattern's text is scanned rather than parsed. The units are P * (L + W * C): P is
    the product of the minimum of every counted repeat (``{n}``, ``{n,}``, ``{n,m}``;
    ``{,m}`` and a minimum of 0 count as 1), nested or not; L is the text's length; C is
    the number of ``[``, ``\\p`` and ``\\P`` in it; and W is `_HIGHLIGHT_ATOM_WEIGHT`.
    Repeats one after another are multiplied as if nested, and an escaped brace or
    bracket counts too, so the units are never fewer than compiling writes out, and may
    be more. A pattern that turns on verbose mode, whose repeats the scan cannot read,
    has no bound.

    Parameters:
        pattern_text: The pattern, as the ``regex`` module is to compile it.

    Returns:
        The units, or once they pass `_HIGHLIGHT_COMPILE_LIMIT` some number past it, as
        the scan stops there; None for a pattern in verbose mode.
    """
    if _VERBOSE_FLAGS.search(pattern_text):
        return None
    per_copy = len(pattern_text) + _HIGHLIGHT_ATOM_WEIGHT * len(
        _EXPENSIVE_ATOM.findall(pattern_text)
    )
    widest = len(str(_HIGHLIGHT_COMPILE_LIMIT))
    units = per_copy
    for repeat in _COUNTED_REPEAT.finditer(pattern_text):
        minimum = repeat.group(1).lstrip('0')
        # A minimum wider than the limit is past it, and is not converted at any length.
        if len(minimum) > widest:
            return _HIGHLIGHT_COMPILE_LIMIT + 1
        units *= max(1, int(minimum or '0'))
        if units > _HIGHLIGHT_COMPILE_LIMIT:
            break
    return units


def string_choices_cache_key(
    param_qualified_name: str, partial_query: str, search_id: int, qtype: str, limit: int
) -> str:
    """Return the cache key of one answer of `api_string_search_choices`.

    The variable parts are hashed to a fixed width: the partial query is the user's own
    text, and the whole could otherwise outgrow memcached's limit on a key's length.

    Parameters:
        param_qualified_name: The string field being completed.
        partial_query: What the user has typed so far.
        search_id: The search the choices are restricted to.
        qtype: The query type the choices match by.
        limit: How many choices the answer holds at most.
    """
    digest = hashlib.sha256(
        json.dumps([param_qualified_name, partial_query, search_id, qtype, limit]).encode()
    ).hexdigest()
    return (
        settings.CACHE_SERVER_PREFIX + settings.CACHE_KEY_PREFIX + ':stringsearchchoices:' + digest
    )


################################################################################
#
# MAJOR INTERNAL ROUTINES
#
################################################################################


def url_to_search_params(
    request_get: Mapping[str, str],
    allow_errors: bool = False,
    allow_regex_errors: bool = False,
    return_slugs: bool = False,
    pretty_results: bool = False,
    allow_empty: bool = False,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Convert a URL to a set of selections and extras.

    This is the MAIN routine for taking a URL and parsing it for searching.

    OPUS lets users put nice readable things in the URL, like "planet=Jupiter"
    rather than "planet_id=3".

    This function takes the URL params and translates them into a list that
    contains 2 dictionaries::

        The first dict is the user selections: keys of the dictionary are
            param_names of data columns in the data table; values represent
            the user's selections.
        The 2nd dict is any extras being passed by user, like qtypes that
            define what types of queries will be performed for each
            param-value set in the first dict, units for numeric values,
            or sort order.

    **The shape of a selections value depends on the mode flags below**, which is
    why it is annotated as `Any` rather than pinned to one type. In the default
    mode a value is a list, one entry per search clause. Under `return_slugs` it
    is a single value per slug instead -- the empty string for a slug the caller
    sent empty -- and `qtypes` and `units` in the extras change shape with it, to
    one value per slug rather than a list per qualified name. Under
    `pretty_results` a mult value is the joined string rather than the list, and
    a numeric value is the text it formats to rather than the number.

    NOTE: Pass request_get = request.GET to this func please (This func doesn't
    return an http response so unit tests freak if you pass it an HTTP request)

    If allow_errors is True, then even if a value can't be parsed, the rest
    of the slugs are processed and the bad slug is just marked with None.

    If allow_regex_errors is True, then even if a regex is badly formatted,
    the rest of the slugs are processed and the bad slug is just marked with
    None.

    If return_slugs is True, the indexes into selections are slug names, not
    qualified names (table.column).

    If pretty_results is True, the resulting values are unparsed back into
    strings based on the ParamInfo format.

    If allow_empty is True, then search terms that have no values for either
    min or max are kept. This is used to create UI forms for search widgets.

    Example command line usage::

        from opus_app.apps.search.views import *
        from django.http import QueryDict
        q = QueryDict("planet=Saturn&bundleid=COISS_2&qtype-bundleid=begins&rightasc1=10&order=time1,-RINGGEOringcenterdistance")
        (selections,extras) = url_to_search_params(q)
        selections
            {'obs_general.planet_id': ['Saturn'],
             'obs_pds.bundle_id': ['COISS_2'],
             'obs_general.right_asc1': [10.0],
             'obs_general.right_asc2': [None]}
        extras
            {'order': (['obs_general.time1',
                        'obs_ring_geometry.ring_center_distance',
                        'obs_general.opus_id'],
                       [False, True, False]),
             'qtypes': {'obs_pds.bundle_id': ['begins'],
                        'obs_general.right_asc': ['any']},
             'units': {'obs_general.right_asc': ['degrees']}}
    """
    # selections is deliberately `Any`-valued: what a value holds is decided by
    # this function's mode flags, and the docstring above states the shape each
    # mode produces. qtypes and units are uniform and are typed exactly.
    selections: dict[str, Any] = {}
    extras: dict[str, Any] = {}
    qtypes: dict[str, Any] = {}
    units: dict[str, Any] = {}
    order_params: list[str] | None = []
    order_descending_params: list[bool] | None = []

    # Note that request_get.items() automatically gets rid of duplicate entries
    # because it returns a dict.
    search_params = list(request_get.items())
    used_slugs = []

    if 'order' not in [x[0] for x in search_params]:
        # If there's no order slug, then force one
        search_params.append(('order', settings.DEFAULT_SORT_ORDER))

    # Go through the search_params one at a time and use whatever slug we find
    # to look for the other ones we could be paired with.
    for slug, value in search_params:
        orig_slug = slug
        if slug in used_slugs:
            continue

        if slug == 'order':
            all_order = value
            order_params, order_descending_params = parse_order_slug(all_order)
            if order_params is None:
                return None, None
            extras['order'] = (order_params, order_descending_params)
            used_slugs.append(slug)
            continue

        if slug in settings.SLUGS_NOT_IN_DB:
            used_slugs.append(slug)
            continue

        # STRING and RANGE types can can have multiple clauses ORed together by
        # putting "_NNN" after the slug name.
        clause_num = 1
        clause_num_str = ''
        if '_' in slug:
            clause_num_str = slug[slug.rindex('_') :]
            try:
                clause_num = int(clause_num_str[1:])
                if clause_num > 0:
                    slug = slug[: slug.rindex('_')]
                else:
                    raise ValueError
            except ValueError:
                # If clause_num is not a positive integer, leave the slug as is.
                # If the slug is unknown, it will be caught later as an unknown
                # slug.
                clause_num = 1
                clause_num_str = ''

        # Find the master param_info
        param_info = None
        # The unit is the unit we want the field to be in
        is_unit = None
        # The sourceunit is used by normalizeurl to allow the conversion of
        # values from one unit to another. The original unit is available in
        # "sourceunit" and the destination unit is available in "unit".
        # sourceunit should not be used anywhere else.
        if slug.startswith('qtype-'):  # like qtype-time=all
            slug = slug[6:]
            slug_no_num = strip_numeric_suffix(slug)
            if slug_no_num != slug:
                log.error(
                    'url_to_search_params: qtype slug has ' + 'numeric suffix "%r"', orig_slug
                )
                return None, None
            param_info = get_param_info_by_slug(slug, 'qtype')
        elif slug.startswith('unit-'):  # like unit-observationduration=msec
            is_unit = True
            slug = slug[5:]
            slug_no_num = strip_numeric_suffix(slug)
            if slug_no_num != slug:
                log.error('url_to_search_params: unit slug has ' + 'numeric suffix "%r"', orig_slug)
                return None, None
            param_info = get_param_info_by_slug(slug, 'qtype')
        elif slug.startswith('sourceunit-'):
            slug = slug[11:]
            slug_no_num = strip_numeric_suffix(slug)
            if slug_no_num != slug:
                log.error(
                    'url_to_search_params: sourceunit slug has ' + 'numeric suffix "%r"', orig_slug
                )
                return None, None
            param_info = get_param_info_by_slug(slug, 'qtype')
        else:
            param_info = get_param_info_by_slug(slug, 'search')
        if not param_info:
            log.error('url_to_search_params: unknown slug "%r"', orig_slug)
            return None, None

        slug_no_num = strip_numeric_suffix(slug)

        param_qualified_name = param_info.param_qualified_name()
        if param_qualified_name == 'obs_pds.opus_id':
            # Force OPUS_ID to be searched from obs_general for efficiency
            # even though the user sees it in PDS Constraints.
            param_qualified_name = 'obs_general.opus_id'
        param_qualified_name_no_num = strip_numeric_suffix(param_qualified_name)
        (form_type, form_type_format, form_type_unit_id) = parse_form_type(param_info.form_type)
        valid_units = get_valid_units(form_type_unit_id)

        if param_info.slug:  # pragma: no cover - currently always true
            # Kill off all the original slugs
            pi_slug_no_num = strip_numeric_suffix(param_info.slug)
            used_slugs.append(pi_slug_no_num + clause_num_str)
            used_slugs.append(pi_slug_no_num + '1' + clause_num_str)
            used_slugs.append(pi_slug_no_num + '2' + clause_num_str)
            used_slugs.append('qtype-' + pi_slug_no_num + clause_num_str)
            used_slugs.append('unit-' + pi_slug_no_num + clause_num_str)
            used_slugs.append('sourceunit-' + pi_slug_no_num + clause_num_str)
        if param_info.old_slug:
            # Kill off all the old slugs - this prevents cases where someone
            # uses the new slug and old slug names in the same query.
            pi_old_slug_no_num = strip_numeric_suffix(param_info.old_slug)
            used_slugs.append(pi_old_slug_no_num + clause_num_str)
            used_slugs.append(pi_old_slug_no_num + '1' + clause_num_str)
            used_slugs.append(pi_old_slug_no_num + '2' + clause_num_str)
            used_slugs.append('qtype-' + pi_old_slug_no_num + clause_num_str)
            used_slugs.append('unit-' + pi_old_slug_no_num + clause_num_str)
            used_slugs.append('sourceunit-' + pi_old_slug_no_num + clause_num_str)

        # Look for an associated qtype.
        # Use the original slug name here since we hope if someone says
        # XXX=5 then they also say qtype-XXX=all
        qtype_slug = 'qtype-' + slug_no_num + clause_num_str
        valid_qtypes: tuple[str, ...] | None = None
        if form_type not in settings.MULT_FORM_TYPES:
            valid_qtypes = settings.STRING_QTYPES
            if form_type in settings.RANGE_FORM_TYPES:
                valid_qtypes = settings.RANGE_QTYPES
        qtype_val = None
        if qtype_slug in request_get:
            qtype_val = request_get[qtype_slug].lower()
            if valid_qtypes is None or qtype_val not in valid_qtypes:
                if allow_errors:  # pragma: no cover - protection against future bugs
                    # We never actually hit this because normalizeurl catches
                    # the bad qtype first
                    qtype_val = None
                else:
                    log.error(
                        'url_to_search_params: Bad qtype value for ' + '"%r": %r',
                        qtype_slug,
                        str(qtype_val),
                    )
                    return None, None
        else:
            if valid_qtypes is not None:
                qtype_val = valid_qtypes[0]  # Default if not specified

        # Look for an associated unit.
        # Use the original slug name here since we hope if someone says
        # XXX=5 then they also say unit-XXX=msec
        unit_slug = 'unit-' + slug_no_num + clause_num_str
        unit_val = None
        if unit_slug in request_get:
            unit_val = request_get[unit_slug].lower()
            if valid_units is None or unit_val not in valid_units:
                if allow_errors:  # pragma: no cover - protection against future bugs
                    # We never actually hit this because normalizeurl catches
                    # the bad unit first
                    unit_val = None
                else:
                    log.error(
                        'url_to_search_params: Bad unit value for ' + '"%r": %r',
                        unit_slug,
                        str(unit_val),
                    )
                    return None, None
        else:
            # Default if not specified
            unit_val = get_default_unit(form_type_unit_id)

        # Look for an associated sourceunit. Sourceunits are created by the UI
        # when the user changes the unit selection on a range widget, so this
        # URL has never passed through normalizeurl.
        # Use the original slug name here since we hope if someone says
        # XXX=5 then they also say sourceunit-XXX=msec
        sourceunit_slug = 'sourceunit-' + slug_no_num + clause_num_str
        # sourceunit_val will be the same as unit_val if sourceunit_slug doesn't
        # exist in the URL
        sourceunit_val = unit_val
        if sourceunit_slug in request_get:
            sourceunit_val = request_get[sourceunit_slug].lower()
            if valid_units is None or sourceunit_val not in valid_units:
                log.error(
                    'url_to_search_params: Bad sourceunit value' + ' for "%r": %r',
                    sourceunit_slug,
                    str(sourceunit_val),
                )
                if allow_errors:  # pragma: no cover -
                    # sourceunit can only show up when called from
                    # normalizeinput, in which case allow_errors is always
                    # True. Since this is an internal error in the UI,
                    # we don't want to throw any kind of error that would freeze
                    # the UI, so we just pretend the sourceunit value wasn't
                    # specified and hope someone looks at the error log.
                    sourceunit_val = None
                else:  # pragma: no cover
                    return None, None

        if form_type in settings.MULT_FORM_TYPES:
            # MULT types have no qtype, units, or 1/2 split.
            # They also can't accept a clause number.
            if clause_num_str:
                log.error(
                    'url_to_search_params: Mult field "%r" has clause'
                    + ' number where none permitted',
                    orig_slug,
                )
                return None, None
            # Presence of qtype or unit slug will be caught earalier

            # If nothing is specified, just ignore the slug.
            values = [x.strip() for x in value.split(',')]
            has_value = False
            for value in values:
                if value:
                    has_value = True
                    break
            if not has_value:
                if pretty_results and return_slugs:  # pragma: no cover -
                    # These must be true in the current usage
                    selections[slug] = ''
                continue
            # Mult form types can be sorted and uniquified to save duplicate
            # queries being built.
            # No other form types can be sorted since their ordering
            # corresponds to qtype/unit ordering.
            new_val: list[str] | str | None = sorted(set(values))
            # Still the sorted list here: the join and the None replacement
            # below are the only things that change what this name holds.
            assert isinstance(new_val, list)
            # Now check to see if the mult values are all valid
            mult_values = import_constants.mult_table(param_qualified_name).ids_for(new_val)
            if len(mult_values) != len(new_val):
                if allow_errors:
                    new_val = None
                else:
                    log.error(
                        'url_to_search_params: Bad mult data for "%r", ' + 'wanted "%r" found "%r"',
                        param_qualified_name,
                        str(new_val),
                        str(mult_values),
                    )
                    return None, None
            if pretty_results and new_val:
                new_val = ','.join(new_val)
            if return_slugs:
                selections[slug] = new_val
            else:
                selections[param_qualified_name] = new_val
            continue

        # This is either a RANGE or a STRING type.

        if form_type in settings.RANGE_FORM_TYPES:
            # For RANGE form types, there can be 1/2 slugs. Just ignore the slug
            # we're currently looking at and start over for simplicity.
            new_param_qualified_names = []
            new_values = []

            for suffix in ('1', '2'):
                new_slug = slug_no_num + suffix + clause_num_str
                new_param_qualified_name = param_qualified_name_no_num + suffix
                new_value: float | str | None = None
                if new_slug in request_get:
                    value = request_get[new_slug].strip()
                    if value:
                        try:
                            # Convert the strings into the internal
                            # representation if necessary. If there is a
                            # sourceunit slug, then we parse the value as
                            # sourceunit, convert it to default as
                            # sourceunit, and convert it back to unit to do the
                            # unit conversion.
                            new_value = parse_unit_value(
                                value, form_type_format, form_type_unit_id, sourceunit_val
                            )
                            if sourceunit_val is not None:
                                default_val = convert_to_default_unit(
                                    new_value, form_type_unit_id, sourceunit_val
                                )
                                new_value = convert_from_default_unit(
                                    default_val, form_type_unit_id, unit_val
                                )

                            # Do a conversion of the given value to the default
                            # units. We do this so that if the conversion throws
                            # an error (like overflow), we mark this search
                            # term as invalid, since it will fail later in
                            # construct_query_string anyway. This allows
                            # normalizeinput to report it as bad immediately.
                            default_val = convert_to_default_unit(
                                new_value, form_type_unit_id, unit_val
                            )

                            if pretty_results:
                                # We keep the returned value in the original
                                # unit rather than converting it, but we have
                                # to specify the unit here so the number
                                # of digits after the decimal can be adjusted.
                                # The actual conversion to the default unit
                                # will happen when creating a query.
                                new_value = format_unit_value(
                                    new_value,
                                    form_type_format,
                                    form_type_unit_id,
                                    unit_val,
                                    convert_from_default=False,
                                )
                        except ValueError as e:
                            new_value = None
                            if not allow_errors:
                                log.error(
                                    'url_to_search_params: Unit ID "%r" '
                                    + 'slug "%r" source unit "%r" unit '
                                    + '"%r" threw ValueError(%r) for %r',
                                    form_type_unit_id,
                                    slug,
                                    sourceunit_val,
                                    unit_val,
                                    e,
                                    value,
                                )
                                return None, None
                    else:
                        new_value = None
                    if return_slugs:
                        # Always put values for present slugs in for
                        # return_slugs
                        if value == '':
                            selections[new_slug] = ''
                        else:
                            selections[new_slug] = new_value
                new_param_qualified_names.append(new_param_qualified_name)
                new_values.append(new_value)
            if return_slugs:
                if not is_single_column_range(param_qualified_name_no_num):
                    # Always include qtype no matter what
                    if param_qualified_name_no_num not in qtypes:  # pragma: no cover -
                        # This should always be true because we only hit
                        # this once for each slug
                        qtypes[param_qualified_name_no_num] = []
                    qtypes[param_qualified_name_no_num].append(qtype_val)
                # Always include unit no matter what
                if param_qualified_name_no_num not in units:  # pragma: no cover -
                    # This should always be true because we only hit
                    # this once for each slug
                    units[param_qualified_name_no_num] = []
                units[param_qualified_name_no_num].append(unit_val)
            elif (
                allow_empty or new_values[0] is not None or new_values[1] is not None
            ):  # pragma: no cover -
                # One of these must be true in current usage
                # If both values are None, then don't include this slug at all
                if new_param_qualified_names[0] not in selections:
                    selections[new_param_qualified_names[0]] = []

                if allow_empty and clause_num_str:
                    range_min_selection = selections[new_param_qualified_names[0]]
                    len_min = len(range_min_selection)
                    # Note: clause_num here will not be a very large
                    # number because allow_empty is only True when it's
                    # called from api_get_widget, and in that case,
                    # clause numbers have already been normalized.
                    if len_min < clause_num:  # pragma: no cover -
                        # This will always be True because the normalized
                        # clause numbers will be in order, and thus it will
                        # always be necessary to add a new entry.
                        range_min_selection += [None] * (clause_num - len_min)
                    range_min_selection[clause_num - 1] = new_values[0]
                else:
                    selections[new_param_qualified_names[0]].append(new_values[0])

                if new_param_qualified_names[1] not in selections:
                    selections[new_param_qualified_names[1]] = []

                if allow_empty and clause_num_str:
                    range_max_selection = selections[new_param_qualified_names[1]]
                    len_max = len(range_max_selection)
                    if len_max < clause_num:  # pragma: no cover -
                        # This will always be True because the normalized
                        # clause numbers will be in order, and thus it will
                        # always be necessary to add a new entry.
                        range_max_selection += [None] * (clause_num - len_max)
                    range_max_selection[clause_num - 1] = new_values[1]
                else:
                    selections[new_param_qualified_names[1]].append(new_values[1])

                if not is_single_column_range(param_qualified_name_no_num):
                    # There was at least one value added or allow_empty
                    # is set - include the qtype
                    if param_qualified_name_no_num not in qtypes:
                        qtypes[param_qualified_name_no_num] = []

                    if allow_empty and clause_num_str:
                        range_qtype = qtypes[param_qualified_name_no_num]
                        len_qtype = len(range_qtype)
                        if len_qtype < clause_num:  # pragma: no cover -
                            # This will always be True because the normalized
                            # clause numbers will be in order, and thus it will
                            # always be necessary to add a new entry.
                            range_qtype += [None] * (clause_num - len_qtype)
                        range_qtype[clause_num - 1] = qtype_val
                    else:
                        qtypes[param_qualified_name_no_num].append(qtype_val)

                # There was at least one value added - include the unit
                if param_qualified_name_no_num not in units:
                    units[param_qualified_name_no_num] = []
                units[param_qualified_name_no_num].append(unit_val)
            continue

        # For STRING form types, there is only a single slug. Just ignore the
        # slug we're currently looking at and start over for simplicity.
        if is_unit or unit_val is not None:  # pragma: no cover -
            # We shouldn't ever get here because string fields have no valid
            # units and this will be caught above
            log.error('url_to_search_params: String field "%r" has unit', orig_slug)
            return None, None
        new_value = ''
        new_slug = slug_no_num + clause_num_str
        if new_slug in request_get:
            new_value = request_get[new_slug]
        if (
            new_value
            and qtype_val == 'regex'
            and not allow_regex_errors
            and _valid_regex(new_value, ascii_column=_is_ascii_field(param_qualified_name_no_num))
            is None
        ):
            if not allow_errors:
                log.error(
                    'url_to_search_params: String "%r" ' + 'slug "%r" is not a valid regex',
                    new_value,
                    slug,
                )
                return None, None
            new_value = None
        if return_slugs:
            selections[new_slug] = new_value
            qtypes[new_slug] = qtype_val
            units[new_slug] = unit_val
        elif allow_empty or (new_value is not None and new_value != ''):  # pragma: no cover -
            # This will always be True because the normalized
            # clause numbers will be in order, and thus it will
            # always be necessary to add a new entry.
            # If the value is None or '', then don't include this slug at all
            if new_value == '':
                new_value = None
            if param_qualified_name_no_num not in selections:
                selections[param_qualified_name_no_num] = []

            if allow_empty and clause_num_str:
                str_selection = selections[param_qualified_name_no_num]
                len_s = len(str_selection)
                if len_s < clause_num:
                    str_selection += [None] * (clause_num - len_s)
                str_selection[clause_num - 1] = new_value
            else:
                selections[param_qualified_name_no_num].append(new_value)

            if param_qualified_name_no_num not in qtypes:
                qtypes[param_qualified_name_no_num] = []

            if allow_empty and clause_num_str:
                str_qtype = qtypes[param_qualified_name_no_num]
                len_qtype = len(str_qtype)
                if len_qtype < clause_num:
                    str_qtype += [None] * (clause_num - len_qtype)
                str_qtype[clause_num - 1] = qtype_val
            else:
                qtypes[param_qualified_name_no_num].append(qtype_val)

    extras['qtypes'] = qtypes
    extras['units'] = units

    # log.debug('url_to_search_params: GET %r *** Selections %r *** Extras %r',
    #           request_get, str(selections), str(extras))

    return selections, extras


class SearchResults(NamedTuple):
    """A search whose results are built: its ``user_searches`` row and its result count."""

    search_id: int
    result_count: int


class _SearchPrunedError(Exception):
    """The ``user_searches`` row a search was registered as is gone or is another search's.

    The pruner removes rows, and an entry cached by a request in flight across a reset of
    the search tables can name an id the re-created table has not handed out, or one a
    later search was given.
    """


def get_search_id(
    selections: dict[str, Any], extras: dict[str, Any], api_code: int | None = None
) -> int | None:
    """Return a search's ``user_searches`` id, building its results if no one has.

    This is THE main data query place. The results, metadata and cart views join the
    search's rows of ``search_results`` as `sql_builder.search_results_source` of the id.

    Parameters:
        selections: The search's constraints, as `url_to_search_params` returns them.
        extras: Its query types, units and order.
        api_code: The API call number to log the search build under.

    Returns:
        The id, or None when the search could not be registered or built.
    """
    results = get_search_results(selections, extras, api_code=api_code)
    return None if results is None else results.search_id


def get_search_results(
    selections: dict[str, Any], extras: dict[str, Any], api_code: int | None = None
) -> SearchResults | None:
    """Register a search, build its results if no worker has, and return its id and count.

    The search is registered in ``user_searches`` (`set_user_search_number`), and its
    row, read by primary key, says whether its results are built. If they are not,
    `_build_search_results` builds them under the row's lock, so that concurrent
    requests for one new search build it once. A search whose row the pruner removed
    after the cache named it is registered afresh, once.

    Parameters:
        selections: The search's constraints.
        extras: Its query types, units and order.
        api_code: The API call number to log the search build under.

    Returns:
        The search's id and result count, or None when the search could not be
        registered or built.
    """
    # Registration and the build each commit on their own, and the build's row lock must
    # end with its own transaction; inside a caller's transaction neither would.
    assert not connection.in_atomic_block, 'a search is built outside any transaction'
    digest = search_hash(selections, extras)
    for _attempt in range(2):
        search_id = set_user_search_number(selections, extras)
        if search_id is None:  # pragma: no cover - pruned during registration
            continue
        try:
            count = _built_count(search_id, digest)
            if count is None:
                count = _build_search_results(search_id, digest, selections, extras, api_code)
        except _SearchPrunedError:
            cache.delete(search_number_cache_key(digest))
            continue
        if count is None:
            return None
        return SearchResults(search_id, count)
    log.error(  # pragma: no cover - the pruner removed the search twice in a row
        'get_search_results: search pruned while registering *** Selections %r *** Extras %r',
        str(selections),
        str(extras),
    )
    return None  # pragma: no cover - ditto


def _built_count(search_id: int, digest: bytes) -> int | None:
    """Return a search's result count, or None if its results are not built yet.

    Parameters:
        search_id: The search's row.
        digest: The search's `search_hash`, which the row has to hold.

    Raises:
        _SearchPrunedError: If the search has no row, or the row is another search's.
    """
    with connection.cursor() as cursor:
        cursor.execute(
            'SELECT result_count, results_built_at, search_hash FROM user_searches WHERE id = %s',
            [search_id],
        )
        row = cursor.fetchone()
    return _count_from_row(search_id, digest, row)


def _count_from_row(search_id: int, digest: bytes, row: tuple[Any, ...] | None) -> int | None:
    """Return a search's result count, or None if its results are not stored yet.

    Parameters:
        search_id: The search's row.
        digest: The search's `search_hash`, which the row has to hold.
        row: The row's ``result_count``, ``results_built_at`` and ``search_hash``, in
            that order, or None if there is no row.

    Raises:
        _SearchPrunedError: If there is no row, or it is another search's.
    """
    if row is None or bytes(row[2]) != digest:
        raise _SearchPrunedError(search_id)
    return None if row[1] is None else int(row[0])


def _build_search_results(
    search_id: int,
    digest: bytes,
    selections: dict[str, Any],
    extras: dict[str, Any],
    api_code: int | None,
) -> int | None:
    """Write a search's rows of ``search_results`` under its row's lock, unless built.

    The row lock is the point concurrent builders serialize on: a second builder of
    the same search waits on ``FOR UPDATE`` until the first commits, then reads the
    committed count and returns it. The wait is bounded by ``[django]
    search_build_timeout``, for the build's transaction only
    (`opus_app.apps.tools.sql_dialect.SQLDialect.lock_wait_limit`). The rows are numbered
    by ``ROW_NUMBER()`` in the search's order, and the count, ``results_built_at`` and
    ``last_used_at`` are written in the transaction that writes them, so a build that
    fails or a worker that dies leaves the search unbuilt. Django's MySQL connection runs
    at ``READ COMMITTED``, so the ``INSERT ... SELECT`` takes no shared locks on the rows
    it reads; on PostgreSQL an ordinary read, as that ``SELECT`` is, takes none at any
    level. Once the transaction has committed, a build of at least
    `_STATISTICS_REFRESH_ROWS` rows has the planner's statistics of
    ``search_results.search_id`` refreshed
    (`opus_app.apps.tools.sql_dialect.SQLDialect.refresh_planner_statistics`), which
    sends nothing on MySQL and never fails the build: a database error getting the
    refresh's cursor is logged and the count returned.

    A search holding a regular expression (`_carries_regex`) runs its ``INSERT ...
    SELECT`` in the dialect's
    `opus_app.apps.tools.sql_dialect.SQLDialect.time_limit` of
    ``settings.SEARCH_REGEX_TIME_LIMIT`` milliseconds: on PostgreSQL a savepoint that sets
    ``statement_timeout`` for that statement alone, and on MySQL nothing, where the server
    stops each match at its ``regexp_time_limit``. That statement running out of time is
    logged in one line, and leaves the search unbuilt as any failed statement does. Any
    other statement of the build, and any other search's, runs with no limit of the
    application's, and one canceled is logged as a failed statement.

    Parameters:
        search_id: The search's row.
        digest: The search's `search_hash`, which the row has to hold.
        selections: The search's constraints.
        extras: Its query types, units and order.
        api_code: The API call number to log the build under.

    Returns:
        The search's result count, or None when the search cannot be rendered, the
        wait for another builder timed out, or a statement failed or ran out of time.

    Raises:
        _SearchPrunedError: If the search has no row, or the row is another search's.
    """
    search = _search_select(selections, extras)
    if search is None:  # pragma: no cover - already caught by previous checks
        log.error(
            '_build_search_results: the search cannot be rendered'
            + ' *** Selections %r *** Extras %r',
            str(selections),
            str(extras),
        )
        return None
    select, order_terms = search
    select.add_column(sql_builder.value(search_id))
    select.add_column(sql_builder.row_number(order_terms))
    select.add_column(sql_builder.column('id', 'obs_general'))
    insert_sql, params = sql_builder.insert_into_select(
        'search_results', ('search_id', 'sort_order', 'obs_general_id'), select
    )

    dialect = sql_dialect.current()
    now = dialect.utc_timestamp()
    # A regular expression is the one part of a search whose time the caller's text
    # decides, and on PostgreSQL nothing but a statement's time limit stops its match.
    carries_regex = _carries_regex(selections, extras)
    # Whether the statement running is the one that limit covers.
    limited = False
    with connection.cursor() as cursor:
        # How long this transaction waits for a row lock, for this transaction only.
        lock_wait = dialect.lock_wait_limit(cursor, settings.SEARCH_BUILD_TIMEOUT)
        try:
            with lock_wait.transaction():
                # Lock the search's row. A request already storing this search's results
                # holds the lock, so this waits until that request commits.
                cursor.execute(
                    'SELECT result_count, results_built_at, search_hash FROM user_searches '
                    'WHERE id = %s FOR UPDATE',
                    [search_id],
                )
                built = _count_from_row(search_id, digest, cursor.fetchone())
                if built is not None:
                    # Another worker built the search while this one waited.
                    return built
                time1 = time.time()
                limited = carries_regex
                with (
                    dialect.time_limit(cursor, settings.SEARCH_REGEX_TIME_LIMIT)
                    if carries_regex
                    else contextlib.nullcontext()
                ):
                    cursor.execute(insert_sql, params)
                    count = int(cursor.rowcount)
                limited = False
                # Every interpolation is the dialect's expression for the time.
                cursor.execute(
                    'UPDATE user_searches SET result_count = %s, '  # nosec B608
                    f'results_built_at = {now}, last_used_at = {now} '
                    'WHERE id = %s',
                    [count, search_id],
                )
        except DatabaseError as e:
            if is_lock_timeout_error(e):
                log.error(
                    '_build_search_results: timed out after %d s waiting for another build'
                    + ' of search %d',
                    settings.SEARCH_BUILD_TIMEOUT,
                    search_id,
                )
            elif limited and dialect.is_time_limit_error(e):
                log.error(
                    '_build_search_results: search %d ran out of its %d ms'
                    + ' for a regular expression',
                    search_id,
                    settings.SEARCH_REGEX_TIME_LIMIT,
                )
            else:  # pragma: no cover - database error
                log.exception(
                    '_build_search_results: "%r" with params "%r" failed',
                    insert_sql,
                    str(tuple(params)),
                )
            return None
        finally:
            _restore_lock_wait(lock_wait)
    log.debug(
        'API %r (%.3f) _build_search_results: %r *** PARAMS %r',
        str(api_code),
        time.time() - time1,
        insert_sql,
        str(params),
    )
    if count >= _STATISTICS_REFRESH_ROWS:
        # The planner learns of the search's rows here rather than from a later sample of
        # the whole table, so the statements that join them are planned for their number.
        # The rows are committed, so a refresh that cannot even get a cursor is skipped, as
        # the dialect skips one that fails, and the build's count stands.
        try:
            with connection.cursor() as cursor:
                dialect.refresh_planner_statistics(cursor, 'search_results', 'search_id')
        except DatabaseError:
            log.exception('_build_search_results: could not refresh the planner statistics')
    return count


def _restore_lock_wait(lock_wait: sql_dialect.LockWaitLimit) -> None:
    """Give the connection back its lock wait after a build, closing a connection that fails.

    The restore must not replace the error a build already logged and answered, so a
    connection that cannot take it is closed, and Django opens a fresh one, with the
    server's default wait, for the next statement.

    Parameters:
        lock_wait: The build's lock wait limit.
    """
    try:
        lock_wait.restore()
    except DatabaseError:  # pragma: no cover - the connection failed during the build
        log.exception('_build_search_results: could not restore the lock wait; reconnecting')
        connection.close()


def _carries_regex(selections: dict[str, Any], extras: dict[str, Any]) -> bool:
    """Return whether a search's WHERE holds a regular-expression match.

    `get_string_query` gives each value whose query type is ``regex`` a match of its own
    (`sql_text.regex_match`), and only a string field takes that query type
    (``settings.STRING_QTYPES``), so the query types of the fields the search constrains
    say it without rendering anything.

    Parameters:
        selections: The search's constraints.
        extras: Its query types, units and order.

    Returns:
        True when a constrained field's query types include ``regex``.
    """
    qtypes = extras.get('qtypes', {})
    return any('regex' in qtypes.get(strip_numeric_suffix(name), ()) for name in selections)


def _search_strings(
    selections: dict[str, Any], extras: dict[str, Any]
) -> tuple[str, str | None, str | None, str | None]:
    """Return the four strings that identify a search.

    Two requests are the same search exactly when these agree: the selections; the
    query types and the units of the parameters it constrains, each None when there are
    none; and the order, None when the request names none.

    Parameters:
        selections: The search's constraints.
        extras: Its query types, units and order.

    Returns:
        The selections, query types, units and order, each as sorted JSON.
    """
    selections_json = json.dumps(sort_dictionary(selections))

    def constrained(values: dict[str, Any]) -> str | None:
        """Return the entries for constrained parameters as sorted JSON, or None."""
        kept = {}
        for name, val in values.items():
            name_no_num = strip_numeric_suffix(name)
            if (
                name_no_num in selections
                or name_no_num + '1' in selections
                or name_no_num + '2' in selections
            ):
                kept[name] = val
        return json.dumps(sort_dictionary(kept)) if kept else None

    qtypes_json = constrained(extras['qtypes']) if 'qtypes' in extras else None
    units_json = constrained(extras['units']) if 'units' in extras else None
    order_json = None
    if 'order' in extras and extras['order'][0]:
        order_json = json.dumps(extras['order'])
    return selections_json, qtypes_json, units_json, order_json


def search_hash(selections: dict[str, Any], extras: dict[str, Any]) -> bytes:
    """Return the SHA-256 digest that identifies a search in ``user_searches``.

    Parameters:
        selections: The search's constraints.
        extras: Its query types, units and order.

    Returns:
        The 32-byte digest of the JSON list of `_search_strings`.
    """
    return hashlib.sha256(json.dumps(list(_search_strings(selections, extras))).encode()).digest()


def search_number_cache_key(digest: bytes) -> str:
    """Return the cache key holding a search's id and the day its row was last stamped."""
    return (
        settings.CACHE_SERVER_PREFIX + settings.CACHE_KEY_PREFIX + ':usersearchno:' + digest.hex()
    )


def set_user_search_number(selections: dict[str, Any], extras: dict[str, Any]) -> int | None:
    """Return a search's ``user_searches`` id, registering the search if it is new.

    The cache maps the search's hash to its id and the day its row was last stamped.
    A hit on a later day stamps the row's ``last_used_at`` (`_stamp_last_used`), so a
    search in daily use is never pruned and no request writes more than once a day.
    A miss inserts the row, letting the unique key on ``search_hash`` refuse a
    duplicate a concurrent request inserted first, and reads that row back instead.
    Either statement commits on its own, before any search build.

    Parameters:
        selections: The search's constraints.
        extras: Its query types, units and order.

    Returns:
        The id, or None if the row a duplicate insert ran into was pruned before it
        could be read.
    """
    digest = search_hash(selections, extras)
    cache_key = search_number_cache_key(digest)
    today = timezone.now().date().isoformat()
    cached = cache.get(cache_key)
    if cached is not None:
        search_id, stamped_on = cached
        # _stamp_last_used sets the row's last_used_at in the database to now. It runs on
        # the search's first use each day; later uses the same day skip it.
        if stamped_on != today and _stamp_last_used(search_id):
            cache.set(cache_key, (search_id, today))
        return int(search_id)

    entry = UserSearches(search_hash=digest, last_used_at=timezone.now())
    try:
        _save_registration(entry)
        search_id, stamped_on = entry.id, today
    except IntegrityError:
        # A concurrent request registered the search first.
        try:
            search_id = UserSearches.objects.values_list('id', flat=True).get(search_hash=digest)
        except UserSearches.DoesNotExist:  # pragma: no cover - pruned in between
            log.error('set_user_search_number: search pruned while registering')
            return None
        # Sets the existing row's last_used_at in the database to now.
        stamped_on = today if _stamp_last_used(search_id) else None
    cache.set(cache_key, (search_id, stamped_on))
    return int(search_id)


def _save_registration(entry: UserSearches) -> None:
    """Insert a search's new row, trying once more if the insert deadlocked.

    Two requests inserting the same digest just after the pruner removed its row can
    deadlock on the removed row's index entry; the server rolls one back, and its second
    attempt finds the other's row.

    Parameters:
        entry: The unsaved row.

    Raises:
        IntegrityError: If a row with the digest exists.
    """
    try:
        entry.save()
    except DatabaseError as e:  # pragma: no cover - two registrations deadlocked
        if not is_deadlock_error(e):
            raise
        entry.save()


def _stamp_last_used(search_id: int) -> bool:
    """Set a search's ``last_used_at`` to now, unless a search build holds its row.

    The stamp is its own short transaction and never waits: a row a search build has
    locked is skipped, and the build's own update stamps it.

    Parameters:
        search_id: The search's row.

    Returns:
        Whether the row was stamped.
    """
    with transaction.atomic(), connection.cursor() as cursor:
        # SKIP LOCKED returns no row, rather than waiting, when a request storing the
        # search's results holds the lock.
        cursor.execute(
            'SELECT id FROM user_searches WHERE id = %s FOR UPDATE SKIP LOCKED', [search_id]
        )
        if cursor.fetchone() is None:
            return False
        # The interpolation is the dialect's expression for the time.
        cursor.execute(
            f'UPDATE user_searches SET last_used_at = {sql_dialect.current().utc_timestamp()} '  # nosec B608
            'WHERE id = %s',
            [search_id],
        )
    return True


# get_param_info_by_slug is called a LOT and turns out to take a significant
# fraction of the execution time since it has to do at least one, and probably
# multiple, database lookups each time it's called. Thus we cache the results.
# We don't use the functools @lru_cache decorator because we need to make
# each return a distinct copy of the ParamInfo, because multiple callers
# mutate the structure after its returned. A slug is the caller's text, so only the
# rows' own spellings are kept (_remember_param_info), which bounds the keys by
# param_info.
_PARAMINFO_CACHE: dict[tuple[str, str], ParamInfo] = {}


def _remember_param_info(key: tuple[str, str], pi: ParamInfo) -> None:
    """Cache the row a slug resolved to, if the slug is one of the row's own spellings.

    The database compares slugs in a collation that ignores case and accents, so endless
    spellings of a slug find the same row. One is cached when, less any trailing ``1`` or
    ``2``, it is the row's ``slug`` or ``old_slug`` less theirs; any other spelling is
    looked up afresh each time.

    Parameters:
        key: The slug as given and the source it was looked up for.
        pi: The row it resolved to.
    """
    spellings = {strip_numeric_suffix(spelling) for spelling in (pi.slug, pi.old_slug) if spelling}
    if strip_numeric_suffix(key[0]) in spellings:
        _PARAMINFO_CACHE[key] = pi


@overload
def get_param_info_by_slug(
    slug: str,
    source: Literal['col'],
    allow_units_override: Literal[True],
    check_valid_units: bool = True,
) -> tuple[ParamInfo | None, str | None]: ...


@overload
def get_param_info_by_slug(
    slug: str,
    source: str,
    allow_units_override: Literal[False] = False,
    check_valid_units: bool = True,
) -> ParamInfo | None: ...


def get_param_info_by_slug(
    slug: str, source: str, allow_units_override: bool = False, check_valid_units: bool = True
) -> ParamInfo | tuple[ParamInfo | None, str | None] | None:
    """Given a slug, look up the corresponding ParamInfo.

    If source == 'col', then this is a column name. We look at the
    slug name as given (current or old). If allow_units_override is True and
    a unit is specified with ":unit", we ignore it when searching for the ParamInfo.
    If check_valid_units is True, we verify that the specified unit is one that is
    permitted on this slug, and reset it to the default if it is a bad unit.
    If check_valid_units is False, we simply return the specified unit, if any, without
    checking. This is useful for normalizeurl.

    If source == 'widget', then this is a widget name. Widget names have a
    '1' on the end even if they are single-column ranges, so we just remove the
    '1' before searching if we don't find the original name.

    If source == 'qtype', then this is a qtype for a column. Qtypes don't have
    any numeric suffix, even if though the columns do, so we just add on a '1'
    if we don't find the original name. This also gets used for looking up
    'unit' slugs.

    If source == 'search', then this is a search term. Numeric search terms
    can always have a '1' or '2' suffix even for single-column ranges.

    The return value is the ParamInfo structure. In the case of source == 'col' and
    allow_units_override == True, the return is a tuple consisting of the ParamInfo
    and the requested unit string.
    """
    assert source in ('col', 'widget', 'qtype', 'search')

    # Qtypes are forbidden from having a numeric suffix`
    if source == 'qtype' and slug[-1] in ('1', '2'):  # pragma: no cover -
        # always caught by caller
        log.error(
            'get_param_info_by_slug: Qtype slug "%r" has unpermitted ' + 'numeric suffix', slug
        )
        return None

    desired_units = None
    if source == 'col' and allow_units_override and ':' in slug:
        slug, _, desired_units = slug.partition(':')
        desired_units = desired_units.lower()

    pi = None
    key = (slug, source)
    if key in _PARAMINFO_CACHE:
        pi = _PARAMINFO_CACHE[key]
    else:
        # Current slug as given
        try:
            pi = ParamInfo.objects.get(slug=slug)
        except ParamInfo.DoesNotExist:
            pass

        if not pi:
            # Old slug as given
            try:
                pi = ParamInfo.objects.get(old_slug=slug)
            except ParamInfo.DoesNotExist:
                pass

    if pi:
        if source == 'col' and allow_units_override:  # pragma: no cover -
            # always caught by caller
            if (
                check_valid_units
                and desired_units is not None
                and not pi.is_valid_unit(desired_units)
            ):
                log.error(
                    'get_param_info_by_slug: Slug "%r" unit "%r" invalid -using default',
                    slug,
                    desired_units,
                )
                desired_units = None
            _remember_param_info(key, pi)
            return copy.copy(pi), desired_units

        if source == 'search':
            if slug[-1] in ('1', '2'):
                # Search slug has 1/2, param_info has 1/2 - all is good
                _remember_param_info(key, pi)
                return copy.copy(pi)
            # For a single-column range, the slug we were given MUST end
            # in a '1' or '2' - but for non-range types, it's OK to not
            # have the '1' or '2'. Note the non-single-column ranges were
            # already dealt with above.
            (form_type, _form_type_format, _form_type_unit_id) = parse_form_type(pi.form_type)
            if form_type in settings.RANGE_FORM_TYPES:  # pragma: no cover -
                # We are missing the numeric suffix - import error
                return None

        _remember_param_info(key, pi)
        return copy.copy(pi)

    # For widgets, if this is a multi-column range, return the version with
    # the '1' suffix.
    if source == 'widget':
        try:
            pi = ParamInfo.objects.get(slug=slug + '1')
        except ParamInfo.DoesNotExist:
            pass
        if not pi:
            try:
                pi = ParamInfo.objects.get(old_slug=slug + '1')
            except ParamInfo.DoesNotExist:
                pass
        if pi:
            _remember_param_info(key, pi)
            return copy.copy(pi)

    # Q-types can never have a '1' or '2' suffix, but the database entries
    # might.
    if source == 'qtype' and slug[-1] not in ('1', '2'):
        try:
            pi = ParamInfo.objects.get(slug=slug + '1')
        except ParamInfo.DoesNotExist:
            pass
        if not pi:
            try:
                pi = ParamInfo.objects.get(old_slug=slug + '1')
            except ParamInfo.DoesNotExist:
                pass
        if pi:
            _remember_param_info(key, pi)
            return copy.copy(pi)

    # Searching on a single-column range is done with '1' or '2' suffixes
    # even though the database entry is just a single column without a numeric
    # suffix.
    if source == 'search' and (slug[-1] == '1' or slug[-1] == '2'):
        try:
            pi = ParamInfo.objects.get(slug=slug[:-1])
        except ParamInfo.DoesNotExist:
            pass
        if not pi:
            try:
                pi = ParamInfo.objects.get(old_slug=slug[:-1])
            except ParamInfo.DoesNotExist:
                pass
        if pi:
            (form_type, _form_type_format, _form_type_unit_id) = parse_form_type(pi.form_type)
            if form_type not in settings.RANGE_FORM_TYPES:
                # Whoops! It's not a range, but we have a numeric suffix.
                return None
            _remember_param_info(key, pi)
            return copy.copy(pi)

    log.error('get_param_info_by_slug: Slug "%r" source "%r" not found', slug, source)

    if source == 'col' and allow_units_override:
        return None, None

    return None


################################################################################
#
# CREATE AN SQL QUERY
#
################################################################################


def construct_query_string(
    selections: dict[str, Any], extras: dict[str, Any]
) -> tuple[str | None, list[Any] | None]:
    """Given a set selections,extras generate the appropriate SQL SELECT"""
    search = _search_select(selections, extras)
    if search is None:
        return None, None
    select, order_terms = search
    select.add_column(sql_builder.column('id', 'obs_general'))
    for order_column, descending in order_terms:
        select.add_order_by(order_column, descending=descending)

    sql, clause_params = select.build()
    log.debug('SEARCH SQL: %r *** PARAMS %r', sql, str(clause_params))
    return sql, clause_params


def _search_select(
    selections: dict[str, Any], extras: dict[str, Any]
) -> tuple[sql_builder.Select, list[tuple[Any, bool]]] | None:
    """Return the FROM and WHERE of a search, and the terms it is ordered by.

    Parameters:
        selections: The search's constraints, as `url_to_search_params` returns them.
        extras: Its query types, units and order.

    Returns:
        A `sql_builder.Select` of ``obs_general`` with the tables the search reads
        joined and its constraints as the WHERE, but no columns and no ORDER BY; and the
        search's order as `(expression, descending)` pairs. None when a constraint or
        the order cannot be rendered.
    """
    all_qtypes = extras.get('qtypes', [])
    all_units = extras.get('units', [])
    finished_ranges = []  # Ranges are done for both sides at once so track
    # which are finished to avoid duplicates

    clauses = []
    obs_tables = set()
    mult_tables = set()

    # We always have to have obs_general since it's the master keeper of IDs
    obs_tables.add('obs_general')

    # We sort this so that testing results are predictable
    for param_qualified_name in sorted(selections.keys()):
        value_list = selections[param_qualified_name]
        # Lookup info about this param_qualified_name
        param_qualified_name_no_num = strip_numeric_suffix(param_qualified_name)
        param_info = _get_param_info_by_qualified_name(param_qualified_name)
        if not param_info:
            log.error(
                'construct_query_string: No param_info for "%r"'
                + ' *** Selections %r *** Extras *** %r',
                param_qualified_name,
                str(selections),
                str(extras),
            )
            return None
        cat_name = param_info.category_name

        if param_qualified_name_no_num in all_qtypes:
            qtypes = all_qtypes[param_qualified_name_no_num]
        else:
            qtypes = []
        if param_qualified_name_no_num in all_units:
            units = all_units[param_qualified_name_no_num]
        else:
            units = []

        (form_type, _form_type_format, _form_type_unit_id) = parse_form_type(param_info.form_type)

        if form_type in settings.MULT_FORM_TYPES:
            # This is where we convert from the "pretty" name the user selected
            # to the internal name stored in the database and mapped to the
            # mult table.
            mult_values = import_constants.mult_table(param_qualified_name).ids_for(value_list)
            if len(mult_values) != len(value_list):
                log.error(
                    'construct_query_string: Bad mult data for "%r", '
                    + 'found %r'
                    + ' *** Selections %r *** Extras *** %r',
                    param_qualified_name,
                    str(mult_values),
                    str(selections),
                    str(extras),
                )
                return None
            if mult_values:
                mult_clause: sql_builder.Expr
                if form_type == 'GROUP':
                    # Single-valued mult. We can be efficient by seeing if the field
                    # contents is in the list of search values.
                    mult_clause = sql_builder.in_values(
                        sql_builder.column(param_info.name, cat_name), mult_values
                    )
                else:
                    # Multi-valued mult (multisel): the column holds a list, and the
                    # observation matches when the list holds any of the search values,
                    # which its junction table answers.
                    mult_clause = sql_builder.list_contains_any(
                        cat_name, param_info.name, mult_values
                    )
                category = resolve_category(cat_name)
                if category.is_selector:
                    # The selector's table holds one row per body an observation has
                    # geometry for, so a join would repeat an observation once for each
                    # selected body it has; the observation matches when any row does.
                    mult_clause = sql_builder.exists(
                        category.source,
                        sql_builder.join_exprs(
                            [
                                sql_builder.columns_equal(
                                    sql_builder.column('obs_general_id', cat_name),
                                    sql_builder.column('id', 'obs_general'),
                                ),
                                mult_clause,
                            ],
                            'AND',
                        ),
                    )
                else:
                    obs_tables.add(cat_name)
                clauses.append(mult_clause)

        elif form_type in settings.RANGE_FORM_TYPES:
            # This prevents range queries from getting through twice.
            # If one range side has been processed we can skip the 2nd, because
            # it gets done when the first is.
            if param_qualified_name_no_num in finished_ranges:
                continue

            finished_ranges.append(param_qualified_name_no_num)

            # Longitude queries
            if form_type == 'LONG':
                # This parameter requires a longitudinal query.
                # Both sides of range must be defined by user for this to work.
                clause, params = get_longitude_query(
                    selections, param_qualified_name, qtypes, units
                )
            else:
                # Get the range query object and append it to the query
                clause, params = get_range_query(selections, param_qualified_name, qtypes, units)

            if clause is None:
                return None
            # These builders return both halves together or neither.
            assert params is not None
            clauses.append(sql_builder.Expr(clause, params))
            obs_tables.add(cat_name)

        elif form_type == 'STRING':
            clause, params = get_string_query(selections, param_qualified_name, qtypes)
            if clause is None:
                return None
            # These builders return both halves together or neither.
            assert params is not None
            clauses.append(sql_builder.Expr(clause, params))
            obs_tables.add(cat_name)

        else:  # pragma: no cover - error catchall
            log.error(
                'construct_query_string: Unknown field type "%r" for ' + 'param "%r"',
                form_type,
                param_qualified_name,
            )
            return None

    # Make the ordering terms
    order_terms: list[tuple[Any, bool]] | None = []
    if 'order' in extras:
        order_params, descending_params = extras['order']

        (order_terms, order_mult_tables, order_obs_tables) = create_order_by_terms(
            order_params, descending_params, selections
        )
        if order_terms is None:
            return None
        # create_order_by_terms returns all three or none, and the check above
        # ruled out none.
        assert order_mult_tables is not None
        assert order_obs_tables is not None
        mult_tables |= order_mult_tables
        obs_tables |= order_obs_tables

    select = sql_builder.Select()
    from_source = select.add_from('obs_general')

    # Now JOIN all the obs_ tables together
    add_obs_table_joins(from_source, sorted(obs_tables))
    # And JOIN mult once for each mult column
    add_mult_table_joins(from_source, sorted(mult_tables))

    # Add in the WHERE clauses
    if clauses:
        select.add_where(sql_builder.combine_exprs(clauses, 'AND'))

    # order_terms starts as [] and is only replaced by a non-None list, since the
    # None case returned above.
    assert order_terms is not None
    return select, order_terms


@functools.lru_cache(maxsize=_REGEX_CACHE_SIZE)
def _server_accepts_regex(r: str) -> Literal[True]:
    """Ask the server to compile a regular expression, within a time limit.

    Compiling a pattern can itself take a long time on PostgreSQL, so the check runs in
    the dialect's `sql_dialect.SQLDialect.time_limit` of
    ``settings.SEARCH_REGEX_TIME_LIMIT`` milliseconds, which on MySQL sends nothing. Only
    an acceptance is remembered: a refusal raises, and `functools.lru_cache` does not
    cache a call that raises, so a refusal caused by a lost connection is not taken for
    the pattern's answer.

    Parameters:
        r: The regular expression, as the server's engine reads it
            (`sql_dialect.SQLDialect.regular_expression`).

    Returns:
        True, when the server accepted it.

    Raises:
        django.db.DatabaseError: If the server refused it, or ran out of time compiling
            it.
    """
    dialect = sql_dialect.current()
    cursor = connection.cursor()
    with dialect.time_limit(cursor, settings.SEARCH_REGEX_TIME_LIMIT):
        dialect.check_regular_expression(cursor, r)
    return True


def _valid_regex(r: str, *, ascii_column: bool = False) -> str | None:
    """Return a regular expression the caller typed as the server runs it, if it is valid.

    The caller writes ICU's syntax. The brand's dialect gives the pattern its server
    reads (`sql_dialect.SQLDialect.regular_expression`), refusing one its engine would
    read differently, and the server is then asked to compile it, since OPUS searches
    run the expression there rather than in Python. A pattern the server takes longer to
    compile than the regular expression's time limit allows is refused too
    (`_server_accepts_regex`). Each process remembers the patterns the server accepted, up
    to `_REGEX_CACHE_SIZE` of them.

    Parameters:
        r: The regular expression, as the caller typed it, or folded for an ASCII
            column.
        ascii_column: Whether the column it searches is an ASCII column.

    Returns:
        The pattern to bind, which is not empty, or None when the dialect or the server
        refused it.
    """
    # No need to log a refusal, because it's just bad user input, not a real
    # internal error.
    try:
        pattern = sql_dialect.current().regular_expression(r, ascii_column=ascii_column)
        _server_accepts_regex(pattern)
    except (UnsupportedPatternError, DatabaseError):
        return None
    return pattern


def _is_ascii_field(param_qualified_name: str) -> bool:
    """Return whether a ``<category>.<field>`` name's column is an ASCII column.

    Parameters:
        param_qualified_name: The field's qualified name, without a clause number.
    """
    category, _, name = param_qualified_name.partition('.')
    return is_ascii_column(resolve_category(category).table, name)


def get_string_query(
    selections: dict[str, Any], param_qualified_name: str, qtypes: list[str]
) -> sql_builder.Expr | tuple[None, None]:
    """Builds query for strings.

    The following q-types are supported:
        contains
        begins
        ends
        matches
        excludes

    A value searched for in an ASCII column is folded to ASCII
    (`sql_builder.ascii_comparable`), since no value of the column holds any other
    character; a regular expression is folded without mapping compatibility characters,
    which could become operators. A value searched for in another column is given as the
    brand compares it with that column (`sql_text.search_comparable`). The conditions
    ignore case (`sql_text.text_equals`, `sql_text.text_like`,
    `sql_text.regex_match`), and a regular expression is the brand's form of the
    caller's (`_valid_regex`).

    Returns an `sql_builder.Expr`, which is a `(sql, params)` pair, or the pair
    `(None, None)` if the query cannot be built.
    """
    if selections is None or param_qualified_name not in selections:
        return None, None
    values = selections[param_qualified_name]

    param_info = _get_param_info_by_qualified_name(param_qualified_name)
    # The three sibling clause builders (construct_query_string, get_range_query
    # and get_longitude_query) return (None, None) when the name resolves to no
    # ParamInfo; this one has never had that guard. It is unreachable from either
    # caller today -- construct_query_string resolves the same name and bails
    # first, and api_string_search_choices takes the name off an already-resolved
    # ParamInfo -- so the invariant is asserted rather than a fourth guard being
    # invented, which would be a behavior change on a path nothing reaches.
    assert param_info is not None

    cat_name = param_info.category_name
    name = param_info.name
    table = resolve_category(cat_name).table
    param_column = sql_builder.column(name, cat_name)
    # The choices of any field may be asked for (api_string_search_choices), and a column
    # that is not text is compared through its text (sql_text.text_form).
    if not is_text_search_column(table, name, parse_form_type(param_info.form_type)[0]):
        param_column = sql_text.text_form(param_column)
    ascii_column = is_ascii_column(table, name)

    if len(qtypes) == 0:
        qtypes = ['contains'] * len(values)

    if len(qtypes) != len(values):
        log.error(
            'get_string_query: Inconsistent qtype/values lengths '
            + 'for "%r" '
            + '*** Selections %r *** Qtypes %r ***',
            param_qualified_name,
            str(selections),
            str(qtypes),
        )
        return None, None

    clauses = []

    for idx in range(len(values)):
        value = values[idx]
        qtype = qtypes[idx]
        if ascii_column:
            value = sql_builder.ascii_comparable(value, compatibility=qtype != 'regex')
        elif qtype != 'regex':
            value = sql_text.search_comparable(value, equality=qtype == 'matches')

        if qtype != 'regex':
            value = value.replace('\\', '\\\\')
            if qtype != 'matches':
                value = value.replace('%', '\\%')
                value = value.replace('_', '\\_')

        if qtype == 'contains':
            clause = sql_text.text_like(param_column, '%' + value + '%')
        elif qtype == 'begins':
            clause = sql_text.text_like(param_column, value + '%')
        elif qtype == 'ends':
            clause = sql_text.text_like(param_column, '%' + value)
        elif qtype == 'matches':
            clause = sql_text.text_equals(param_column, value, pad_space=ascii_column)
        elif qtype == 'excludes':
            clause = sql_text.text_like(param_column, '%' + value + '%', negated=True)
        elif qtype == 'regex':
            pattern = _valid_regex(value, ascii_column=ascii_column)
            if pattern is None:
                return None, None
            clause = sql_text.regex_match(param_column, pattern)
        else:  # pragma: no cover - protecting against future bugs
            log.error(
                'get_string_query: Unknown qtype %r '
                + 'for "%r" '
                + '*** Selections %r *** Qtypes %r ***',
                qtype,
                param_qualified_name,
                str(selections),
                str(qtypes),
            )
            return None, None
        clauses.append(clause)

    return sql_builder.combine_exprs(clauses, 'OR')


def get_range_query(
    selections: dict[str, Any],
    param_qualified_name: str,
    qtypes: list[str] | None,
    units: list[str | None] | None,
) -> sql_builder.Expr | tuple[None, None]:
    """Builds query for numeric ranges.

    This can either be a single column range (one table column holds the value)
    or a normal dual-column range (2 table columns hold min and max values).

    The following q-types are supported:
        any
        all
        only
    """
    if selections is None:
        return None, None

    param_info = _get_param_info_by_qualified_name(param_qualified_name)
    if not param_info:
        return None, None

    (_form_type, _form_type_format, form_type_unit_id) = parse_form_type(param_info.form_type)

    param_qualified_name_no_num = strip_numeric_suffix(param_qualified_name)
    param_qualified_name_min = param_qualified_name_no_num + '1'
    param_qualified_name_max = param_qualified_name_no_num + '2'

    values_min = selections.get(param_qualified_name_min, [])
    values_max = selections.get(param_qualified_name_max, [])

    (_form_type, _form_type_format, form_type_unit_id) = parse_form_type(param_info.form_type)

    if qtypes is None or len(qtypes) == 0:
        qtypes = ['any'] * len(values_min)

    if units is None or len(units) == 0:
        default_unit = get_default_unit(form_type_unit_id)
        units = [default_unit] * len(values_min)

    # But, for constructing the query, if this is a single column range,
    # the param_names are both the same
    cat_name = param_info.category_name
    name_no_num = strip_numeric_suffix(param_info.name)
    name_min = name_no_num + '1'
    name_max = name_no_num + '2'

    if is_single_column_range(param_qualified_name):
        param_qualified_name_min = param_qualified_name_no_num
        param_qualified_name_max = param_qualified_name_no_num
        name_min = name_max = name_no_num
        for qtype in qtypes:
            if qtype != 'any':
                log.error(
                    'get_range_query: bad qtype "%r" '
                    + 'for "%r" '
                    + '*** Selections %r *** Qtypes %r *** Units %r',
                    qtype,
                    param_qualified_name,
                    str(selections),
                    str(qtypes),
                    str(units),
                )
                return None, None
        # qtypes are meaningless for single column ranges!
        qtypes = ['any'] * len(values_min)

    column_min = sql_builder.column(name_min, cat_name)
    column_max = sql_builder.column(name_max, cat_name)

    if (
        len(qtypes) != len(values_min)
        or len(units) != len(values_min)
        or len(values_min) != len(values_max)
    ):
        log.error(
            'get_range_query: Inconsistent qtype/unit/min/max lengths '
            + 'for "%r" '
            + '*** Selections %r *** Qtypes %r *** Units %r',
            param_qualified_name,
            str(selections),
            str(qtypes),
            str(units),
        )
        return None, None

    clauses = []

    for idx in range(len(values_min)):
        unit = units[idx]
        try:
            value_min = convert_to_default_unit(values_min[idx], form_type_unit_id, unit)
            value_max = convert_to_default_unit(values_max[idx], form_type_unit_id, unit)
        except KeyError:
            log.error(
                'get_range_query: Unknown unit "%r" for "%r" '
                + '*** Selections %r *** Qtypes %r *** Units %r',
                unit,
                param_qualified_name,
                str(selections),
                str(qtypes),
                str(units),
            )
            return None, None
        except ValueError:
            log.error(
                'get_range_query: Unit "%r" on "%r" conversion failed '
                + '*** Selections %r *** Qtypes %r *** Units %r',
                unit,
                param_qualified_name,
                str(selections),
                str(qtypes),
                str(units),
            )
            return None, None

        qtype = qtypes[idx]

        # Each qtype pairs one side of the user's range with one column: which
        # column and which direction is all that distinguishes them.
        if qtype == 'all':
            # param_name_min <= value_min AND param_name_max >= value_max
            sides = ((column_min, '<=', value_min), (column_max, '>=', value_max))
        elif qtype == 'only':
            # param_name_min >= value_min AND param_name_max <= value_max
            sides = ((column_min, '>=', value_min), (column_max, '<=', value_max))
        elif qtype == 'any' or qtype == '':
            # param_name_min <= value_max AND param_name_max >= value_min
            sides = ((column_max, '>=', value_min), (column_min, '<=', value_max))
        else:
            log.error(
                'get_range_query: Unknown qtype "%r" '
                + 'for "%r" '
                + '*** Selections %r *** Qtypes %r *** Units %r',
                qtype,
                param_qualified_name,
                str(selections),
                str(qtypes),
                str(units),
            )
            return None, None

        # A side the user left blank contributes nothing, and if both are blank
        # this entry contributes no clause at all.
        side_clauses = [
            sql_builder.binary_op(side_column, operator, sql_builder.value(side_value))
            for side_column, operator, side_value in sides
            if side_value is not None
        ]
        if side_clauses:
            clauses.append(sql_builder.join_exprs(side_clauses, 'AND'))

    return sql_builder.combine_exprs(clauses, 'OR')


def get_longitude_query(
    selections: dict[str, Any],
    param_qualified_name: str,
    qtypes: list[str] | None,
    units: list[str | None] | None,
) -> sql_builder.Expr | tuple[None, None]:
    """Builds query for longitude ranges.

    Both sides of the range must be specified.

    The following q-types are supported:
        any
        all
        only
    """
    if selections is None:
        return None, None

    param_info = _get_param_info_by_qualified_name(param_qualified_name)
    if not param_info:
        return None, None

    (_form_type, _form_type_format, form_type_unit_id) = parse_form_type(param_info.form_type)

    param_qualified_name_no_num = strip_numeric_suffix(param_qualified_name)
    param_qualified_name_min = param_qualified_name_no_num + '1'
    param_qualified_name_max = param_qualified_name_no_num + '2'

    values_min = selections.get(param_qualified_name_min, [])
    values_max = selections.get(param_qualified_name_max, [])

    # But, for constructing the query, if this is a single column range,
    # the param_names are both the same
    cat_name = param_info.category_name
    name_no_num = strip_numeric_suffix(param_info.name)
    # The half-width of the observation's own longitude range.
    column_d_long = sql_builder.column('d_' + name_no_num, cat_name)

    (_form_type, _form_type_format, form_type_unit_id) = parse_form_type(param_info.form_type)

    if qtypes is None or len(qtypes) == 0:
        qtypes = ['any'] * len(values_min)

    if units is None or len(units) == 0:
        default_unit = get_default_unit(form_type_unit_id)
        units = [default_unit] * len(values_min)

    if (
        len(qtypes) != len(values_min)
        or len(units) != len(values_min)
        or len(values_min) != len(values_max)
    ):
        log.error(
            'get_longitude_query: Inconsistent qtype/unit/min/max lengths '
            + 'for "%r" '
            + '*** Selections %r *** Qtypes %r *** Units %r',
            param_qualified_name,
            str(selections),
            str(qtypes),
            str(units),
        )
        return None, None

    clauses = []

    for idx in range(len(values_min)):
        unit = units[idx]
        try:
            value_min = convert_to_default_unit(values_min[idx], form_type_unit_id, unit)
            value_max = convert_to_default_unit(values_max[idx], form_type_unit_id, unit)
        except KeyError:
            log.error(
                'get_longitude_query: Unknown unit "%r" for "%r" '
                + '*** Selections %r *** Qtypes %r *** Units %r',
                unit,
                param_qualified_name,
                str(selections),
                str(qtypes),
                str(units),
            )
            return None, None
        except ValueError:
            log.error(
                'get_longitude_query: Unit "%r" on "%r" conversion '
                + 'failed '
                + '*** Selections %r *** Qtypes %r *** Units %r',
                unit,
                param_qualified_name,
                str(selections),
                str(qtypes),
                str(units),
            )
            return None, None

        qtype = qtypes[idx]

        if value_min is None and value_max is None:
            # Ignore if nothing to search on
            continue

        if value_min is None or value_max is None:
            # Pretend this is a range query - fake up a new selections and
            # qtypes containing only this one entry
            new_selections = {
                param_qualified_name_min: [value_min],
                param_qualified_name_max: [value_max],
            }
            new_qtypes = [qtype]
            range_clause, range_params = get_range_query(
                new_selections, param_qualified_name, new_qtypes, None
            )
            if range_clause is None:
                return None, None
            # get_range_query returns both halves together or neither.
            assert range_params is not None
            clause = sql_builder.Expr(range_clause, range_params)

        elif is_single_column_range(param_qualified_name):
            # A single column range doesn't have center and d_ fields
            if qtype != 'any':
                log.error(
                    'get_longitude_query: Bad qtype "%r" for "%r" '
                    + '*** Selections %r *** Qtypes %r *** Units %r',
                    qtype,
                    param_qualified_name,
                    str(selections),
                    str(qtypes),
                    str(units),
                )
                return None, None
            param_column = sql_builder.column(name_no_num, cat_name)
            # Normal range MIN to MAX, or a wraparound range MIN to 360 plus
            # 0 to MAX, which is the same pair of comparisons under OR.
            operator = 'AND' if value_max >= value_min else 'OR'
            clause = sql_builder.join_exprs(
                [
                    sql_builder.binary_op(param_column, '>=', sql_builder.value(value_min)),
                    sql_builder.binary_op(param_column, '<=', sql_builder.value(value_max)),
                ],
                operator,
            )

        else:
            # Find the midpoint and dx of the user's range
            if value_max >= value_min:
                longit = (value_min + value_max) / 2.0
            else:
                longit = (value_min + value_max + 360.0) / 2.0
            longit = longit % 360.0
            d_long = (longit - value_min) % 360.0
            separation = sql_builder.angular_separation(
                sql_builder.column(name_no_num, cat_name), longit
            )

            # The observation matches when the two ranges overlap ("any"),
            # when the observation's range covers the user's ("all"), or when
            # the user's covers the observation's ("only") - each is the same
            # comparison of the center separation against a sum or difference
            # of the two half-widths.
            if qtype == 'any' or qtype == '':
                bound = sql_builder.binary_op(sql_builder.value(d_long), '+', column_d_long)
            elif qtype == 'all':
                bound = sql_builder.binary_op(column_d_long, '-', sql_builder.value(d_long))
            elif qtype == 'only':
                bound = sql_builder.binary_op(sql_builder.value(d_long), '-', column_d_long)
            else:
                log.error(
                    'get_longitude_query: Unknown qtype "%r" '
                    + 'for "%r"'
                    + '*** Selections %r *** Qtypes %r *** Units %r',
                    qtype,
                    param_qualified_name,
                    str(selections),
                    str(qtypes),
                    str(units),
                )
                return None, None
            clause = sql_builder.binary_op(separation, '<=', bound)

        clauses.append(clause)

    return sql_builder.combine_exprs(clauses, 'OR')


def add_obs_table_joins(from_source: sql_builder.FromSource, obs_tables: Iterable[str]) -> None:
    """LEFT JOIN each category's table onto ``obs_general``, under the category's name.

    The joins are LEFT because an observation that has no row in one of these
    tables must still appear in the result, with that table's columns NULL. A category
    that is not a table of its own (`opus_app.apps.tools.db_utils.resolve_category`) joins
    its table under the category's name, so that every ``<category>.<column>`` reference
    reads it; a surface geometry body's category adds the body's id to the condition,
    ``AND <category>.target_name = %s``, so a search naming two bodies joins the table
    twice. The selector category is never asked for: several of an observation's rows
    are in it, so a search's constraint on it is an ``EXISTS`` (`_search_select`) and a
    results column or a sort order naming its field is `selector_label`.

    Parameters:
        from_source: The `sql_builder.FromSource` for obs_general.
        obs_tables: The categories to join, in the order they should appear.
            obs_general itself is skipped: it is the source, not a join.

    Raises:
        LookupError: If the `search` app has no model for a category's table.
    """
    for table in obs_tables:
        if table == 'obs_general':
            continue
        category = resolve_category(table)
        condition = sql_builder.columns_equal(
            sql_builder.column('id', 'obs_general'), sql_builder.column('obs_general_id', table)
        )
        target_condition = category.target_condition()
        if target_condition is not None:
            condition = sql_builder.join_exprs([condition, target_condition], 'AND')
        from_source.add_join('LEFT', category.source, condition)


def add_mult_table_joins(
    from_source: sql_builder.FromSource, mult_tables: Iterable[tuple[str, bool, str, str]]
) -> None:
    """LEFT JOIN ``mult`` onto each ``obs_`` column that holds a mult id.

    Parameters:
        from_source: The `sql_builder.FromSource` to hang the joins on.
        mult_tables: (alias, is_multigroup, category, field_name) tuples, in the order
            they should appear, each joining ``mult`` under its alias
            (`app_utils.mult_alias`) for the field ``<category>.<field_name>``. A
            MULTIGROUP column holds a JSON list rather than a single id, so it joins on
            the list's first element.
    """
    for alias, is_multigroup, category, field_name in mult_tables:
        mult_column = sql_builder.column(field_name, category)
        if is_multigroup:
            # For a MULTIGROUP field, we just sort on the first value
            mult_column = sql_builder.json_extract_first(mult_column)
        field_id = import_constants.mult_field_id(f'{category}.{field_name}')
        from_source.append_join(sql_builder.mult_join(alias, field_id, mult_column))


def search_results_join_condition(table_name: str) -> sql_builder.Expr:
    """Return the condition that ties a table's rows to a search's results.

    A search's results (`sql_builder.search_results_source`) hold one row per matching
    observation, whose ``id`` is its obs_general.id. obs_general therefore joins to them
    on its own primary key, while every other ``obs_`` table joins on the
    ``obs_general_id`` it carries.

    Parameters:
        table_name: The ``obs_`` table being tied to the search.
    """
    if table_name == 'obs_general':
        own_column = sql_builder.column('id', table_name)
    else:
        own_column = sql_builder.column('obs_general_id', table_name)
    return sql_builder.columns_equal(
        own_column, sql_builder.column('id', sql_builder.SEARCH_RESULTS_ALIAS)
    )


################################################################################
#
# INTERNAL SUPPORT ROUTINES
#
################################################################################


# _PARAMINFO_CACHE is keyed by slug, so the lookups by qualified name cannot use it
# and have this cache of their own, keyed by (category_name, name). A name with no
# param_info row is cached as None.
_PARAMINFO_BY_NAME_CACHE: dict[tuple[str, str], ParamInfo | None] = {}


def _cached_param_info(cat_name: str, name: str) -> ParamInfo | None:
    """Return the param_info row for one column, reading it once per process.

    The row is shared by every caller in the process, so a caller that changes it
    copies it first.

    Parameters:
        cat_name: The table the column is in.
        name: The column's name.

    Returns:
        The row, or None when no row describes that column.
    """
    key = (cat_name, name)
    if key not in _PARAMINFO_BY_NAME_CACHE:
        try:
            pi: ParamInfo | None = ParamInfo.objects.get(category_name=cat_name, name=name)
        except ParamInfo.DoesNotExist:
            pi = None
        _PARAMINFO_BY_NAME_CACHE[key] = pi
    return _PARAMINFO_BY_NAME_CACHE[key]


def _get_param_info_by_qualified_name(param_qualified_name: str) -> ParamInfo | None:
    "Given a qualified name cat.name return the ParamInfo"
    if param_qualified_name.find('.') == -1:
        return None

    cat_name = param_qualified_name.split('.')[0]
    name = param_qualified_name.split('.')[1]

    pi = _cached_param_info(cat_name, name)
    if pi is None:
        # Single column range queries will not have the numeric suffix
        pi = _cached_param_info(cat_name, strip_numeric_suffix(name))
    if pi is None:
        return None
    return copy.copy(pi)


def is_single_column_range(param_qualified_name: str) -> bool:
    "Given a qualified name cat.name return True if it's a single-column range"
    cat_name = param_qualified_name.split('.')[0]
    name = param_qualified_name.split('.')[1]

    # Single column range queries will not have the numeric suffix
    return _cached_param_info(cat_name, strip_numeric_suffix(name)) is not None


def parse_order_slug(all_order: str | None) -> tuple[list[str] | None, list[bool] | None]:
    "Given a list of slugs a,b,-c,d create the params and descending lists"
    order_params = []
    order_descending_params = []

    if not all_order:
        all_order = settings.DEFAULT_SORT_ORDER
    if settings.FINAL_SORT_ORDER not in all_order.replace('-', '').split(','):
        all_order += ',' + settings.FINAL_SORT_ORDER
    orders = all_order.split(',')
    for order in orders:
        descending = order[0] == '-'
        order = order.strip('-')
        param_info = get_param_info_by_slug(order, 'col', allow_units_override=False)
        if not param_info:
            log.error('parse_order_slug: Unable to resolve order ' + 'slug "%r"', order)
            return None, None
        order_param = param_info.param_qualified_name()
        if order_param == 'obs_pds.opus_id':
            # Force opus_id to be from obs_general for efficiency
            order_param = 'obs_general.opus_id'
        order_params.append(order_param)
        order_descending_params.append(descending)

    return order_params, order_descending_params


def selector_label(
    category_name: str, field_name: str, selections: Mapping[str, Any] | None
) -> sql_builder.Expr:
    """Return the label a selector field shows for an observation, as one value.

    A selector category holds one row per body an observation has, so joining it for a
    results column or a sort order would repeat the observation once for each body.
    This is instead a subquery correlated with ``obs_general``: the alphabetically
    first label, ``MIN`` of ``mult.label``, of the observation's bodies -- of the bodies
    the search selects when its selections constrain the field, of every body
    otherwise -- and NULL for an observation with none. The label is what a mult field
    sorts by and shows, so the column and the sort agree.

    Parameters:
        category_name: The selector category, such as ``obs_surface_geometry_name``.
        field_name: Its field, such as ``target_name``.
        selections: The search's constraints, or None for a list no search made, such as
            the cart.

    Returns:
        ``(SELECT MIN(<alias>.label) FROM <table> AS <category> LEFT JOIN mult AS <alias>
        ... WHERE <category>.obs_general_id=obs_general.id [AND <category>.<field> IN
        (...)])``, with the field's id and the selected bodies' ids as parameters.

    Raises:
        LookupError: If the field has no ``mult_field`` row, or the `search` app no model
            for the category's table.
    """
    qualified_name = f'{category_name}.{field_name}'
    alias = mult_alias(qualified_name)
    field_column = sql_builder.column(field_name, category_name)
    select = sql_builder.Select()
    select.add_column(sql_builder.min_of(sql_builder.column('label', alias)))
    select.add_from(resolve_category(category_name).source).append_join(
        sql_builder.mult_join(alias, import_constants.mult_field_id(qualified_name), field_column)
    )
    select.add_where(
        sql_builder.columns_equal(
            sql_builder.column('obs_general_id', category_name),
            sql_builder.column('id', 'obs_general'),
        )
    )
    if selections is not None and qualified_name in selections:
        selected = import_constants.mult_table(qualified_name).ids_for(selections[qualified_name])
        # url_to_search_params refuses a mult value that names no row and leaves out a
        # field given no value, so a field in the selections names at least one row.
        assert selected
        select.add_where(sql_builder.in_values(field_column, selected))
    return sql_builder.scalar_subquery(select)


def create_order_by_terms(
    order_params: list[str],
    descending_params: list[bool],
    selections: Mapping[str, Any] | None = None,
) -> tuple[list[tuple[Any, bool]] | None, set[tuple[str, bool, str, str]] | None, set[str] | None]:
    """Given params and descending lists, make the ORDER BY terms.

    A mult field sorts by the label of its ``mult`` row. A selector field
    (`opus_app.apps.tools.db_utils.ResolvedCategory.is_selector`) sorts by
    `selector_label`, which asks for no join.

    Parameters:
        order_params: The qualified names (``<category>.<field>``) to sort by, most
            significant first; there is at least one.
        descending_params: For each name in `order_params`, at the same position,
            whether it sorts in descending order.
        selections: The search's constraints, or None for a list no search made, such
            as the cart. A selector field sorts by the first label among the bodies the
            search selects in that field, or among all of an observation's bodies when
            it selects none there or `selections` is None.

    Returns:
        The (expression, descending) pairs ready for `sql_builder.Select.add_order_by`,
        in the order of `order_params`, then the ``mult`` joins the terms read, as
        `add_mult_table_joins` takes them, then the ``obs_`` tables the caller has to
        join in. All three are None when a name in `order_params` resolves to no
        ``param_info`` row, which is logged.
    """
    order_mult_tables = set()
    order_obs_tables = set()
    assert order_params  # There should always be an ordering
    order_terms = []
    for i in range(len(order_params)):
        order_slug = order_params[i]
        pi = _get_param_info_by_qualified_name(order_slug)
        if not pi:
            log.error('create_order_by_terms: Unable to resolve order' + ' slug "%r"', order_slug)
            return None, None, None
        (form_type, _form_type_format, _form_type_unit_id) = parse_form_type(pi.form_type)
        if form_type in settings.MULT_FORM_TYPES and resolve_category(pi.category_name).is_selector:
            order_terms.append(
                (selector_label(pi.category_name, pi.name, selections), descending_params[i])
            )
            continue
        order_column = sql_builder.column(pi.name, pi.category_name)
        order_obs_tables.add(pi.category_name)
        if form_type in settings.MULT_FORM_TYPES:
            # A mult field holds an id, so it sorts by the text of the label its mult row
            # carries rather than by the value stored in the row, and never by the rank.
            alias = mult_alias(pi.param_qualified_name())
            order_column = sql_builder.column('label', alias)
            is_multigroup = form_type == 'MULTIGROUP'
            order_mult_tables.add((alias, is_multigroup, pi.category_name, pi.name))
        elif is_text_search_column(resolve_category(pi.category_name).table, pi.name, form_type):
            # These sort without regard to case, on each brand by its own terms.
            order_terms += [
                (key, descending_params[i]) for key in sql_text.text_sort_keys(order_column)
            ]
            continue
        order_terms.append((order_column, descending_params[i]))

    return order_terms, order_mult_tables, order_obs_tables
