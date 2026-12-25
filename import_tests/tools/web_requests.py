"""The requests the web answers suite makes of the application, in the order it makes them.

Every statement whose text depends on the database brand is rendered by the dialect layer,
`opus_app.apps.tools.sql_dialect`. The requests are chosen so that every method of it the
application calls on either brand is reached through the public API or a management
command, on the schema the suite imported from the mini-holdings fixture, but for the one
that recognizes a deadlock, which no request can make happen on demand.
`import_tests.test_web_answers` compares each answer with the one recorded in
``import_tests/goldens/web_answers.json``.

The steps run in this order in one process (`import_tests.tools.web_session`), so a step
sees the search cache rows and the carts the steps before it left. Every search either
names a sort or takes the default one, and every sort ends with the OPUS id, which is
unique, so every list's order is fully determined.

A step both brands answer alike has one expected answer. A step whose answer depends on
the brand names why in `WebRequest.brands_differ`, and has one expected answer per brand.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode

#: An observation of each kind the metadata, files and images requests ask about: a
#: Cassini ISS image with surface geometry, and a Galileo SSI image.
ISS_OPUS_ID = 'co-iss-n1622062587'
SSI_OPUS_ID = 'go-ssi-c0165141200'

#: The session id the second cart's requests name, in two spellings the cart takes for one
#: session: its letters in another case and a trailing space.
OTHER_SESSION = 'WebAnswers '
OTHER_SESSION_RESPELLED = 'webanswers'

#: The session id the third cart's requests name, spelled as the second cart's are: the
#: first request with capitals and a trailing space, the later ones without.
THIRD_SESSION = 'ThirdCart '
THIRD_SESSION_RESPELLED = 'thirdcart'


@dataclass(frozen=True)
class WebRequest:
    """One step of the web answers suite.

    Attributes:
        name: The step's name, which keys its expected answer.
        url: The request's path and query, for a step that makes a request.
        action: What the step does, one of `import_tests.tools.web_session.ACTIONS`.
        client: The test client that makes the request; each has a session of its own.
        settings: Django settings overridden for the step.
        constants: Module constants of the application set for the step, by their dotted
            names.
        options: The step's own options: the options of a ``prune`` step, and the
            ``table`` a ``get_while_table_locked`` step locks.
        brands_differ: Why the two brands answer differently, for a step whose answer is
            expected per brand; None for a step both brands must answer alike.
    """

    name: str
    url: str | None = None
    action: str = 'get'
    client: str = 'main'
    settings: dict[str, Any] = field(default_factory=dict)
    constants: dict[str, Any] = field(default_factory=dict)
    options: dict[str, Any] = field(default_factory=dict)
    brands_differ: str | None = None

    def as_step(self) -> dict[str, Any]:
        """Return the step as `import_tests.tools.web_session` reads it.

        Returns:
            The step's fields but `brands_differ`, as a JSON object.
        """
        return {
            'name': self.name,
            'url': self.url,
            'action': self.action,
            'client': self.client,
            'settings': self.settings,
            'constants': self.constants,
            'options': self.options,
        }


def _url(path: str, params: dict[str, str]) -> str:
    """Return a path with its query, each value encoded as a browser would send it.

    Parameters:
        path: The path.
        params: The query's parameters, in order.

    Returns:
        The path and the encoded query.
    """
    return f'{path}?{urlencode(params)}'


def _data(params: dict[str, str]) -> str:
    """Return a ``data.json`` request.

    Parameters:
        params: Its parameters.

    Returns:
        The request.
    """
    return _url('/api/data.json', params)


def _string_search(field_id: str, qtype: str, value: str, cols: str) -> str:
    """Return a ``data.json`` request searching one string field with one query type.

    Parameters:
        field_id: The field.
        qtype: The query type.
        value: The text searched for.
        cols: The columns returned.

    Returns:
        The request.
    """
    return _data({field_id: value, f'qtype-{field_id}': qtype, 'cols': cols})


def _choices(field_id: str, params: dict[str, str]) -> str:
    """Return a string-choices request.

    Parameters:
        field_id: The field whose choices are asked for.
        params: The request's other parameters.

    Returns:
        The request.
    """
    return _url(f'/__api/stringsearchchoices/{field_id}.json', {'reqno': '1', **params})


def _cart(action: str, params: dict[str, str]) -> str:
    """Return a cart request.

    Parameters:
        action: The cart endpoint, such as ``add`` or ``status``.
        params: The request's other parameters.

    Returns:
        The request.
    """
    return _url(f'/__cart/{action}.json', {'reqno': '1', **params})


#: Why a back reference is answered differently: PostgreSQL's engine reads a back
#: reference differently from ICU's, so its dialect refuses the pattern as invalid.
_BACK_REFERENCE = (
    'PostgreSQL refuses a back reference as an invalid pattern, since its regular expression '
    'engine does not read one as ICU does; MySQL runs it'
)

#: The columns a string search on the note returns.
_NOTE_COLS = 'opusid,note'

#: The columns a string search on the bundle returns.
_BUNDLE_COLS = 'opusid,bundleid'

#: A search narrow enough to list in full, which the sorts reorder.
_SORTED_SEARCH = {'instrument': 'Hubble WFPC2,Hubble STIS,Voyager UVS,Pic du Midi 1.06m'}

#: The settings under which string choices are listed over every observation rather than
#: within the search.
_EVERY_OBSERVATION = {'STRINGCHOICE_FULL_SEARCH_COUNT_THRESHOLD': 0}

#: The constant capping how many index steps PostgreSQL's string choices take before they
#: read the rows instead, which MySQL's statement does not have.
_STEP_CAP = 'opus_app.apps.tools.sql_dialect.postgresql._DISTINCT_VALUES_STEP_CAP'

#: The columns the sorts return: an ASCII column, a numeric one that may be NULL, a
#: column that is neither ASCII nor numeric, and a mult field.
_SORTED_COLS = 'opusid,productid,observationduration,note,target'

#: The time limit, in milliseconds, of the string-choices statements of the step whose
#: statements wait on a locked table until their limit stops them.
_CHOICES_TIME_LIMIT_MS = 100

#: The search the lock wait step makes while another transaction holds its row, which no
#: earlier step makes.
_LOCKED_SEARCH = _url('/api/meta/result_count.json', {'planet': 'Neptune', 'note': 'Tethys'})

#: The search the prune steps count the rows of, before and after the prune.
_PRUNED_SEARCH = _url('/api/meta/result_count.json', {'planet': 'Saturn', 'note': 'quality'})

REQUESTS: tuple[WebRequest, ...] = (
    # Text search on obs_pds.note, a string-search column that is not ASCII: each query
    # type, mixed case, accented letters, a trailing space, and LIKE's own characters.
    WebRequest(
        'note_contains_mixed_case', _string_search('note', 'contains', 'QuAlItY', _NOTE_COLS)
    ),
    # Capital A with grave and Y with diaeresis, which compare as the letters without them.
    WebRequest(
        'note_contains_accented',
        _string_search('note', 'contains', 'QU\u00c0LIT\u0178', _NOTE_COLS),
    ),
    WebRequest(
        'note_contains_trailing_space', _string_search('note', 'contains', 'Quality ', _NOTE_COLS)
    ),
    WebRequest(
        'note_contains_underscore', _string_search('note', 'contains', 'unk_sat', _NOTE_COLS)
    ),
    WebRequest(
        'note_contains_percent_literal', _string_search('note', 'contains', 'unk%sat', _NOTE_COLS)
    ),
    WebRequest('note_begins', _string_search('note', 'begins', 'data Q', _NOTE_COLS)),
    WebRequest('note_ends', _string_search('note', 'ends', 'GOOD', _NOTE_COLS)),
    WebRequest('note_matches', _string_search('note', 'matches', 'data quality GOOD', _NOTE_COLS)),
    # Small a and o with diaeresis.
    WebRequest(
        'note_matches_accented',
        _string_search('note', 'matches', 'D\u00e4t\u00e4 qu\u00e4lity g\u00f6od', _NOTE_COLS),
    ),
    WebRequest(
        'note_matches_trailing_space',
        _string_search('note', 'matches', 'Data quality good ', _NOTE_COLS),
    ),
    # A no-break space, which compares as a space, and a control character, which a match
    # passes over.
    WebRequest(
        'note_matches_no_break_space',
        _string_search('note', 'matches', 'Data\u00a0quality good', _NOTE_COLS),
    ),
    WebRequest(
        'note_matches_control',
        _string_search('note', 'matches', 'Data quality\u0001 good', _NOTE_COLS),
    ),
    # Sharp s, which a match finds equal to ss in either case, and which a contains search,
    # comparing one character at a time, finds equal to none.
    WebRequest(
        'note_matches_sharp_s',
        _string_search(
            'note', 'matches', '2011 HF103, \u00dfR1, 4X4, 19.967 INT, 3 IMAGE', _NOTE_COLS
        ),
    ),
    WebRequest('note_contains_sharp_s', _string_search('note', 'contains', '\u00dfr1', _NOTE_COLS)),
    # A combining acute accent, and a spacing one, which a contains search finds equal to
    # no character of the column's.
    WebRequest(
        'note_contains_combining_mark',
        _string_search('note', 'contains', 'qu\u0301ality', _NOTE_COLS),
    ),
    WebRequest(
        'note_contains_acute_accent',
        _string_search('note', 'contains', 'quality\u00b4good', _NOTE_COLS),
    ),
    WebRequest('note_excludes', _string_search('note', 'excludes', 'n/a', _NOTE_COLS)),
    WebRequest(
        'note_regex', _string_search('note', 'regex', '^data quality (good|POOR)$', _NOTE_COLS)
    ),
    WebRequest(
        'note_regex_lookahead', _string_search('note', 'regex', 'data(?= QUALITY f)', _NOTE_COLS)
    ),
    WebRequest(
        'note_regex_lookbehind', _string_search('note', 'regex', '(?<=quality )poor', _NOTE_COLS)
    ),
    # Word boundaries, a quoted dot, and a closing brace that no quantifier opened.
    WebRequest(
        'note_regex_word_boundary', _string_search('note', 'regex', '\\bquality\\b', _NOTE_COLS)
    ),
    WebRequest(
        'note_regex_not_word_boundary', _string_search('note', 'regex', 'q\\Buality', _NOTE_COLS)
    ),
    WebRequest('note_regex_quoted', _string_search('note', 'regex', '\\Q.\\E', _NOTE_COLS)),
    WebRequest('note_regex_unescaped_brace', _string_search('note', 'regex', 'good}', _NOTE_COLS)),
    WebRequest('note_regex_invalid', _string_search('note', 'regex', '(unclosed', _NOTE_COLS)),
    # obs_mission_hubble.hst_pi_name, the other string-search column that is not ASCII.
    WebRequest(
        'hstpiname_contains', _string_search('HSTpiname', 'contains', 'JOHN t.', 'opusid,HSTpiname')
    ),
    WebRequest(
        'hstpiname_matches_accented',
        _string_search('HSTpiname', 'matches', 'Cl\u00e4rke, John T.', 'opusid,HSTpiname'),
    ),
    # Text search on obs_pds.bundle_id, an ASCII column, which holds upper- and lower-case
    # values: each query type, mixed case, a trailing space, and clauses ORed together.
    WebRequest(
        'bundleid_contains_mixed_case',
        _string_search('bundleid', 'contains', 'CoUvIs', _BUNDLE_COLS),
    ),
    # Capital I with acute, which compares as the letter without it.
    WebRequest(
        'bundleid_contains_accented',
        _string_search('bundleid', 'contains', 'VG\u00cdSS', _BUNDLE_COLS),
    ),
    WebRequest(
        'bundleid_begins', _string_search('bundleid', 'begins', 'cassini_UVIS_', _BUNDLE_COLS)
    ),
    WebRequest('bundleid_ends', _string_search('bundleid', 'ends', 'S_2055', _BUNDLE_COLS)),
    WebRequest(
        'bundleid_matches_trailing_space',
        _string_search('bundleid', 'matches', 'vgiss_6109 ', _BUNDLE_COLS),
    ),
    WebRequest('bundleid_excludes', _string_search('bundleid', 'excludes', 'o', _BUNDLE_COLS)),
    WebRequest('bundleid_regex', _string_search('bundleid', 'regex', '^vg_280[13]$', _BUNDLE_COLS)),
    WebRequest(
        'bundleid_regex_lookbehind',
        _string_search('bundleid', 'regex', '(?<=VG_)2802', _BUNDLE_COLS),
    ),
    # Case told apart and not, from the pattern's start; a negated set; and a letter
    # written as a hexadecimal escape in braces and as a four-digit one.
    WebRequest(
        'bundleid_regex_case_sensitive',
        _string_search('bundleid', 'regex', '(?-i)^vg', _BUNDLE_COLS),
    ),
    WebRequest(
        'bundleid_regex_case_insensitive',
        _string_search('bundleid', 'regex', '(?i)^vg_2802$', _BUNDLE_COLS),
    ),
    WebRequest(
        'bundleid_regex_negated_set',
        _string_search('bundleid', 'regex', '^VG_280[^13]$', _BUNDLE_COLS),
    ),
    WebRequest(
        'bundleid_regex_hex_escape',
        _string_search('bundleid', 'regex', '^\\x{56}G_2802$', _BUNDLE_COLS),
    ),
    WebRequest(
        'bundleid_regex_unicode_escape',
        _string_search('bundleid', 'regex', '^\\u0056G_2802$', _BUNDLE_COLS),
    ),
    WebRequest(
        'bundleid_clauses',
        _data(
            {
                'bundleid_1': 'VG_2810',
                'qtype-bundleid_1': 'matches',
                'bundleid_2': 'ebrocc',
                'qtype-bundleid_2': 'begins',
                'cols': _BUNDLE_COLS,
            }
        ),
    ),
    # The fullwidth forms of C34503, which a search of an ASCII column folds to ASCII.
    WebRequest(
        'primaryfilespec_contains_fullwidth',
        _string_search(
            'primaryfilespec',
            'contains',
            '\uff23\uff13\uff14\uff15\uff10\uff13',
            'opusid,primaryfilespec',
        ),
    ),
    WebRequest(
        'surfacegeometrytargetlist_contains',
        _string_search(
            'surfacegeometrytargetlist', 'contains', 'kiviuq', 'opusid,surfacegeometrytargetlist'
        ),
    ),
    # Numeric and time ranges with each query type.
    WebRequest(
        'duration_range',
        _data(
            {
                'observationduration1': '1000',
                'observationduration2': '2000',
                'cols': 'opusid,observationduration',
            }
        ),
    ),
    WebRequest(
        'duration_minimum_units',
        _data(
            {
                'observationduration1': '1000',
                'unit-observationduration': 'minutes',
                'cols': 'opusid,observationduration',
            }
        ),
    ),
    *(
        WebRequest(
            f'time_{qtype}',
            _data(
                {
                    'time1': '2005-06-01',
                    'time2': '2005-07-01',
                    'qtype-time': qtype,
                    'cols': 'opusid,time1,time2',
                }
            ),
        )
        for qtype in ('any', 'all', 'only')
    ),
    *(
        WebRequest(
            f'ringradius_{qtype}',
            _data(
                {
                    'RINGGEOringradius1': '100000',
                    'RINGGEOringradius2': '120000',
                    'qtype-RINGGEOringradius': qtype,
                    'cols': 'opusid,RINGGEOringradius1,RINGGEOringradius2',
                }
            ),
        )
        for qtype in ('any', 'all', 'only')
    ),
    # Longitudes, compared by their angular distance from the range's center, one range
    # wrapping through zero.
    *(
        WebRequest(
            f'longitude_wrapping_{qtype}',
            _data(
                {
                    'RINGGEOJ2000longitude1': '340',
                    'RINGGEOJ2000longitude2': '60',
                    'qtype-RINGGEOJ2000longitude': qtype,
                    'cols': 'opusid,RINGGEOJ2000longitude1,RINGGEOJ2000longitude2',
                }
            ),
        )
        for qtype in ('any', 'all', 'only')
    ),
    WebRequest(
        'rightasc_any',
        _data({'rightasc1': '150', 'rightasc2': '210', 'cols': 'opusid,rightasc1,rightasc2'}),
    ),
    # Mult constraints, one on a field of single values and one on a list of them.
    WebRequest(
        'mult_instrument',
        _data({'instrument': 'cassini iss,VOYAGER ISS', 'cols': 'opusid,instrument'}),
    ),
    WebRequest('mult_target_list', _data({'target': 'Rhea,Kiviuq', 'cols': 'opusid,target'})),
    WebRequest(
        'mult_and_string',
        _data({'planet': 'Saturn', 'note': 'quality', 'cols': 'opusid,planet,note'}),
    ),
    # A body's surface geometry: a latitude range, and a longitude range wrapping through zero.
    WebRequest(
        'surface_geometry_latitude',
        _data(
            {
                'surfacegeometrytargetname': 'Titan',
                'SURFACEGEOtitan_planetographiclatitude1': '-20',
                'SURFACEGEOtitan_planetographiclatitude2': '20',
                'cols': 'opusid,SURFACEGEOtitan_planetographiclatitude1,SURFACEGEOtitan_planetographiclatitude2',
            }
        ),
    ),
    WebRequest(
        'surface_geometry_longitude',
        _data(
            {
                'SURFACEGEOtitan_IAUwestlongitude1': '300',
                'SURFACEGEOtitan_IAUwestlongitude2': '30',
                'cols': 'opusid,SURFACEGEOtitan_IAUwestlongitude1,SURFACEGEOtitan_IAUwestlongitude2',
            }
        ),
    ),
    # Sorts, each ending with the OPUS id: a text column ascending and descending, a
    # numeric one either way, a list's first label, a body's label, and several fields.
    WebRequest(
        'sort_ascii_ascending',
        _data({**_SORTED_SEARCH, 'order': 'productid', 'cols': _SORTED_COLS}),
    ),
    WebRequest(
        'sort_ascii_descending',
        _data({**_SORTED_SEARCH, 'order': '-productid', 'cols': _SORTED_COLS}),
    ),
    WebRequest(
        'sort_not_ascii_ascending', _data({**_SORTED_SEARCH, 'order': 'note', 'cols': _SORTED_COLS})
    ),
    WebRequest(
        'sort_numeric_ascending',
        _data({**_SORTED_SEARCH, 'order': 'observationduration', 'cols': _SORTED_COLS}),
    ),
    WebRequest(
        'sort_numeric_descending',
        _data({**_SORTED_SEARCH, 'order': '-observationduration', 'cols': _SORTED_COLS}),
    ),
    WebRequest(
        'sort_list_first_label', _data({**_SORTED_SEARCH, 'order': '-target', 'cols': _SORTED_COLS})
    ),
    WebRequest(
        'sort_several',
        _data(
            {
                **_SORTED_SEARCH,
                'order': 'instrument,-note,observationduration',
                'cols': _SORTED_COLS,
            }
        ),
    ),
    WebRequest(
        'sort_body_label',
        _data(
            {
                'surfacegeometrytargetname': 'Rhea,Kiviuq,Titan',
                'order': 'surfacegeometrytargetname',
                'cols': 'opusid,surfacegeometrytargetname',
                'limit': '20',
            }
        ),
    ),
    # An ASCII column holding upper- and lower-case values, which sort as one case.
    WebRequest(
        'sort_ascii_mixed_case',
        _data(
            {
                'bundleid_1': 'VG_2801',
                'qtype-bundleid_1': 'matches',
                'bundleid_2': 'uranus',
                'qtype-bundleid_2': 'begins',
                'bundleid_3': 'cassini',
                'qtype-bundleid_3': 'begins',
                'order': 'bundleid',
                'cols': _BUNDLE_COLS,
                'limit': '300',
            }
        ),
    ),
    # A column of a table that holds rows for only some of the observations listed.
    WebRequest(
        'data_optional_table_column',
        _data({**_SORTED_SEARCH, 'order': 'opusid', 'cols': 'opusid,HSTpiname'}),
    ),
    # Pages of a sorted search, and the counts.
    WebRequest(
        'page_middle',
        _data(
            {
                **_SORTED_SEARCH,
                'order': 'productid',
                'startobs': '11',
                'limit': '7',
                'cols': 'opusid,productid',
            }
        ),
    ),
    WebRequest(
        'page_past_end',
        _data(
            {
                **_SORTED_SEARCH,
                'order': 'productid',
                'startobs': '30',
                'limit': '7',
                'cols': 'opusid,productid',
            }
        ),
    ),
    WebRequest(
        'result_count', _url('/api/meta/result_count.json', {'planet': 'Saturn', 'note': 'quality'})
    ),
    WebRequest('result_count_everything', '/api/meta/result_count.json'),
    # Mult counts: a list field's junction table, a body selector, a child table's field.
    WebRequest(
        'mults_list_field', _url('/api/meta/mults/target.json', {'instrument': 'Cassini UVIS'})
    ),
    WebRequest('mults_body_selector', '/api/meta/mults/surfacegeometrytargetname.json'),
    WebRequest('mults_child_table', '/api/meta/mults/VGISSfilter.json'),
    WebRequest(
        'mults_with_string_search',
        _url('/api/meta/mults/planet.json', {'note': 'quality', 'qtype-note': 'contains'}),
    ),
    # Range endpoints.
    WebRequest(
        'endpoints_duration',
        _url('/api/meta/range/endpoints/observationduration.json', {'instrument': 'Cassini ISS'}),
    ),
    WebRequest(
        'endpoints_time', _url('/api/meta/range/endpoints/time1.json', {'planet': 'Jupiter'})
    ),
    WebRequest('endpoints_ringradius', '/api/meta/range/endpoints/RINGGEOringradius1.json'),
    WebRequest(
        'endpoints_surface_geometry',
        _url(
            '/api/meta/range/endpoints/SURFACEGEOtitan_planetographiclatitude1.json',
            {'surfacegeometrytargetname': 'Titan'},
        ),
    ),
    # String choices: each kind of match, within a search and over every observation, a
    # truncated list, and a field that is not a string.
    WebRequest('choices_note_contains', _choices('note', {'note': 'QUAL'})),
    WebRequest('choices_note_begins', _choices('note', {'note': 'data', 'qtype-note': 'begins'})),
    WebRequest(
        'choices_note_regex', _choices('note', {'note': '^d.*(good|POOR)$', 'qtype-note': 'regex'})
    ),
    WebRequest(
        'choices_bundleid_within_search',
        _choices('bundleid', {'bundleid': 'co', 'planet': 'Saturn'}),
    ),
    WebRequest(
        'choices_bundleid_every_observation',
        _choices('bundleid', {'bundleid': 'co', 'planet': 'Jupiter'}),
        settings=_EVERY_OBSERVATION,
    ),
    # Over every observation: every value, NULL among them; a prefix of a column that is
    # not ASCII; a prefix and two of them on an ASCII column; two contains clauses; a
    # truncated contains; a contains whose values are in mixed case; and a contains under
    # a cap of one step on PostgreSQL's index stepping, which cuts the stepping off so that
    # the values are read from the rows. The application caches each answer under the
    # field, the first clause's text and query type, the search and the limit, so no two
    # of these share all four, and each one's statements run.
    WebRequest(
        'choices_note_every_value',
        _choices('note', {'planet': 'Jupiter', 'limit': '5'}),
        settings=_EVERY_OBSERVATION,
    ),
    WebRequest(
        'choices_note_begins_every_observation',
        _choices('note', {'note': 'to', 'qtype-note': 'begins', 'planet': 'Jupiter', 'limit': '5'}),
        settings=_EVERY_OBSERVATION,
    ),
    WebRequest(
        'choices_bundleid_begins_every_observation',
        _choices('bundleid', {'bundleid': 'co', 'qtype-bundleid': 'begins', 'planet': 'Jupiter'}),
        settings=_EVERY_OBSERVATION,
    ),
    WebRequest(
        'choices_bundleid_two_prefixes_every_observation',
        _choices(
            'bundleid',
            {
                'bundleid_1': 'vg',
                'qtype-bundleid_1': 'begins',
                'bundleid_2': 'co',
                'qtype-bundleid_2': 'begins',
                'planet': 'Jupiter',
            },
        ),
        settings=_EVERY_OBSERVATION,
    ),
    WebRequest(
        'choices_bundleid_two_contains_every_observation',
        _choices('bundleid', {'bundleid_1': 'vg', 'bundleid_2': 'co', 'planet': 'Jupiter'}),
        settings=_EVERY_OBSERVATION,
    ),
    WebRequest(
        'choices_bundleid_truncated_every_observation',
        _choices('bundleid', {'bundleid': 'vg', 'planet': 'Jupiter', 'limit': '2'}),
        settings=_EVERY_OBSERVATION,
    ),
    WebRequest(
        'choices_bundleid_mixed_case_every_observation',
        _choices('bundleid', {'bundleid': 'uvis', 'planet': 'Jupiter'}),
        settings=_EVERY_OBSERVATION,
    ),
    WebRequest(
        'choices_bundleid_step_cap_every_observation',
        _choices('bundleid', {'bundleid': 'vis', 'planet': 'Jupiter'}),
        settings=_EVERY_OBSERVATION,
        constants={_STEP_CAP: 1},
    ),
    WebRequest('choices_truncated', _choices('note', {'note': 'a', 'limit': '3'})),
    WebRequest('choices_hstpiname', _choices('HSTpiname', {'HSTpiname': 'O'})),
    WebRequest(
        'choices_targetlist_begins',
        _choices(
            'surfacegeometrytargetlist',
            {'surfacegeometrytargetlist': 'ae', 'qtype-surfacegeometrytargetlist': 'begins'},
        ),
    ),
    WebRequest(
        'choices_out_of_time',
        _choices('HSTpiname', {'HSTpiname': 'e'}),
        action='get_while_table_locked',
        settings={
            'STRINGCHOICE_FULL_SEARCH_TIME_THRESHOLD': _CHOICES_TIME_LIMIT_MS,
            'STRINGCHOICE_FULL_SEARCH_TIME_THRESHOLD2': _CHOICES_TIME_LIMIT_MS,
        },
        options={'table': 'obs_mission_hubble'},
    ),
    WebRequest(
        'choices_numeric_field', _choices('observationduration1', {'observationduration1': '1'})
    ),
    # Metadata, categories, product types, files and images.
    WebRequest('metadata', f'/api/metadata/{ISS_OPUS_ID}.json'),
    WebRequest(
        'metadata_columns',
        _url(
            f'/api/metadata/{SSI_OPUS_ID}.json', {'cols': 'opusid,note,target,observationduration'}
        ),
    ),
    WebRequest('categories_observation', f'/api/categories/{ISS_OPUS_ID}.json'),
    WebRequest('categories_search', _url('/api/categories.json', {'target': 'Rhea'})),
    WebRequest('product_types_observation', f'/api/product_types/{ISS_OPUS_ID}.json'),
    WebRequest(
        'product_types_search', _url('/api/product_types.json', {'instrument': 'Galileo SSI'})
    ),
    WebRequest('files_observation', f'/api/files/{ISS_OPUS_ID}.json'),
    WebRequest(
        'files_search', _url('/api/files.json', {'instrument': 'Galileo SSI', 'limit': '3'})
    ),
    WebRequest(
        'images_search', _url('/api/images.json', {'instrument': 'Cassini ISS', 'limit': '3'})
    ),
    WebRequest('image_observation', f'/api/image/thumb/{ISS_OPUS_ID}.json'),
    WebRequest('fields_one', '/api/fields/note.json'),
    WebRequest('help_bundles', '/__help/bundles.html'),
    # A cart: adding, removing to the recycle bin and for good, ranges, everything a
    # search finds, its status, its list, its downloads, and a reset.
    WebRequest('cart_add', _cart('add', {'opusid': ISS_OPUS_ID.upper()})),
    WebRequest(
        'cart_add_several', _cart('add', {'opusid': 'vg-iss-1-s-c3450001,vg-iss-1-s-c3450059'})
    ),
    WebRequest(
        'cart_remove_to_recycle_bin',
        _cart('remove', {'opusid': 'VG-ISS-1-S-C3450001', 'recyclebin': '1'}),
    ),
    WebRequest(
        'cart_add_range',
        _cart(
            'addrange', {'range': f'{SSI_OPUS_ID},go-ssi-c0165167000', 'instrument': 'Galileo SSI'}
        ),
    ),
    WebRequest(
        'cart_remove_range',
        _cart(
            'removerange',
            {'range': 'go-ssi-c0165142045,go-ssi-c0165162800', 'instrument': 'Galileo SSI'},
        ),
    ),
    WebRequest('cart_add_all', _cart('addall', {'bundleid': 'VG_2802', 'view': 'browse'})),
    WebRequest('cart_restore_recycle_bin', _cart('addall', {'view': 'cart', 'recyclebin': '1'})),
    WebRequest('cart_status', _cart('status', {})),
    WebRequest('cart_status_download', _cart('status', {'download': '1'})),
    WebRequest(
        'cart_list', _data({'view': 'cart', 'order': '-productid', 'cols': 'opusid,productid'})
    ),
    WebRequest(
        'cart_csv', _url('/__cart/data.csv', {'cols': 'opusid,instrument,note', 'order': 'note'})
    ),
    WebRequest(
        'download_observation_urls', _url(f'/api/download/{ISS_OPUS_ID}.zip', {'urlonly': '1'})
    ),
    # A second cart, named by a session id the request gives, in two spellings.
    WebRequest(
        'other_cart_add',
        _cart('add', {'opusid': SSI_OPUS_ID, '__sessionid': OTHER_SESSION}),
        client='other',
    ),
    WebRequest(
        'other_cart_status',
        _cart('status', {'__sessionid': OTHER_SESSION_RESPELLED}),
        client='other',
    ),
    WebRequest(
        'other_cart_download_urls',
        _url(
            '/__cart/download.json', {'urlonly': '1', 'types': 'all', '__sessionid': OTHER_SESSION}
        ),
        action='get_archive',
        client='other',
    ),
    # A third cart, named first with capitals and a trailing space and then without, so
    # that each request finds the observation the first one added.
    WebRequest(
        'third_cart_add',
        _cart('add', {'opusid': SSI_OPUS_ID, '__sessionid': THIRD_SESSION}),
        client='third',
    ),
    WebRequest(
        'third_cart_add_again',
        _cart('add', {'opusid': SSI_OPUS_ID, '__sessionid': THIRD_SESSION_RESPELLED}),
        client='third',
    ),
    WebRequest(
        'third_cart_status',
        _cart('status', {'__sessionid': THIRD_SESSION_RESPELLED}),
        client='third',
    ),
    # The search cache: a search registered and built, then reused, then pruned.
    WebRequest('cache_search_built', _PRUNED_SEARCH),
    WebRequest('cache_rows_after_build', action='count_rows'),
    WebRequest('cache_search_reused', _PRUNED_SEARCH),
    WebRequest('cache_rows_after_reuse', action='count_rows'),
    # A build that refreshes the planner's statistics, as one of many rows does.
    WebRequest(
        'cache_search_refreshing_statistics',
        _url('/api/meta/result_count.json', {'mission': 'Cassini'}),
        constants={'opus_app.apps.search.views._STATISTICS_REFRESH_ROWS': 1},
    ),
    # A build that waits for another builder of its search, until the wait runs out, and
    # the same search built once the other has gone.
    WebRequest(
        'cache_search_lock_wait',
        _LOCKED_SEARCH,
        action='get_while_search_locked',
        settings={'SEARCH_BUILD_TIMEOUT': 1},
    ),
    WebRequest('cache_search_after_lock_wait', _LOCKED_SEARCH),
    # Requests that read the schema's version row, while the schema has no version table.
    WebRequest(
        'no_version_table_mults',
        '/api/meta/mults/VGISScamera.json',
        action='get_without_version_table',
    ),
    WebRequest(
        'no_version_table_files',
        f'/api/files/{ISS_OPUS_ID}.json',
        action='get_without_version_table',
    ),
    # Prune every search, then the results an earlier prune left, with the second cart,
    # whose session Django never issued.
    WebRequest('prune_searches', action='prune', options={'max_rows': 0}),
    WebRequest('cache_rows_after_prune', action='count_rows'),
    WebRequest('prune_results', action='prune', options={'max_rows': 0}),
    WebRequest('cache_rows_after_second_prune', action='count_rows'),
    WebRequest('cache_search_after_prune', _PRUNED_SEARCH),
    WebRequest('cart_status_after_prune', _cart('status', {})),
    WebRequest('cart_reset', _cart('reset', {})),
    WebRequest('cart_status_after_reset', _cart('status', {})),
    # Last, because only MySQL registers its search: every step that counts the cache's
    # rows, or names a search by its id, comes before it.
    WebRequest(
        'note_regex_back_reference',
        _string_search('note', 'regex', '(l)\\1', _NOTE_COLS),
        brands_differ=_BACK_REFERENCE,
    ),
)
