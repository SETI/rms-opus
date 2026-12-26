"""Tests for opus_app.apps.tools.icu_regex, the ICU-to-PostgreSQL regular expression whitelist.

These need no database server: each test pins the PostgreSQL text of a pattern, or the
refusal of one. Whether a translation selects the rows ICU's pattern selects is a property
of the two servers; the whitelist's constructs were each checked there, and the pinned
text keeps the translation from drifting.
"""

import random
import re
import sys
import unicodedata

import pytest

from opus_app.apps.tools import icu_regex, sql_dialect
from opus_app.apps.tools.icu_regex import UnsupportedPatternError, to_postgresql

#: ICU's ``.``, ``$`` and ``\v``, as the translation writes them.
_DOT = r'[^\n\v\f\r\u0085\u2028\u2029]'
_END = r'(?=(?:\r\n|(?<!\r)\n|[\v\f\r\u0085\u2028\u2029])?\Z)'
_VERTICAL = r'[\n\v\f\r\u0085\u2028\u2029]'


@pytest.mark.parametrize(
    ('pattern', 'expected'),
    [
        # Literals, anchors and alternation
        ('abc', 'abc'),
        ('x|y', 'x|y'),
        ('a]b', r'a\]b'),
        (r'a\}', r'a\}'),
        ('é', 'é'),
        ('a\x01b', r'a\U00000001b'),
        ('a\x7fb', r'a\U0000007Fb'),
        ('a.c', f'a{_DOT}c'),
        ('^ab$', f'^ab{_END}'),
        ('a$b', f'a{_END}b'),
        # Escapes
        (r'a\Z', f'a{_END}'),
        (r'a\z', r'a\Z'),
        (r'\bcat\b', r'\ycat\y'),
        (r'\Bat', r'\Yat'),
        (r'a\vb', f'a{_VERTICAL}b'),
        (r'\d\D\w\W\s\S\A\t\n\r\f\a\e', r'\d\D\w\W\s\S\A\t\n\r\f\a\e'),
        (r'\cA', r'\cA'),
        (r'\.', r'\.'),
        ('\\\x01', r'\U00000001'),
        # Characters named by their code points
        (r'\x41', r'\U00000041'),
        (r'\x{1F600}', r'\U0001F600'),
        (r'\u00e9', r'\U000000E9'),
        (r'\U0001F600', r'\U0001F600'),
        (r'\0101', r'\U00000041'),
        (r'\01012', r'\U000000412'),
        (r'\0377', r'\U000000FF'),
        (r'a\0400', r'a\U000000200'),
        (r'a\0777', r'a\U0000003F7'),
        (r'a\0378', r'a\U0000001F8'),
        (r'a\0040', r'a\U00000020'),
        (r'a\0018', r'a\U000000018'),
        (r'\x{0000041}', r'\U00000041'),
        # Groups
        ('(a)(?:b)', '(a)(?:b)'),
        ('(?:ab)+', '(?:ab)+'),
        ('(?<n>a)b', '(a)b'),
        ('(?<n1>a)(?<n2>b)', '(a)(b)'),
        ('(?=(a))b(c)', '(?=(?:a))b(c)'),
        ('(?!a)b', '(?!a)b'),
        ('(?<=a)b', '(?<=a)b'),
        ('(?<!a)b', '(?<!a)b'),
        ('(?<=a{1,3}c?)b*', '(?<=a{1,3}c?)b*'),
        ('a(?#comment)b', 'ab'),
        ('a(?#comment)+', 'a+'),
        ('a(?#comment)?b', 'a?b'),
        ('(?#comment)a*', 'a*'),
        # Quoting
        (r'\Qa.b\E*', r'a\.b*'),
        (r'\Qa.b', r'a\.b'),
        ('\\Qa\x01\\E', r'a\U00000001'),
        (r'\Q\E', ''),
        # Leading flags
        ('(?i)abc', 'abc'),
        ('(?-i)abc', '(?c)abc'),
        # Quantifiers
        ('a{2,3}?b+?c*?d??', 'a{2,3}?b+?c*?d??'),
        ('a{2}', 'a{2}'),
        ('a{2,}', 'a{2,}'),
        ('a{255}', 'a{255}'),
        ('(a)*', '(a)*'),
        # Sets
        ('[[:punct:]]', '[' + r'!"#%&' + "'" + r'()*,\-./:;?@\[\\\]_{}' + ']'),
        ('[^[:alpha:]0-9]', '[^[:alpha:]0-9]'),
        (r'[a-c\d\x41-\x43]', r'[a-c\d\U00000041-\U00000043]'),
        ('[-a]', r'[\-a]'),
        ('[^-a]', r'[^\-a]'),
        ('[a-]', r'[a\-]'),
        ('[]a]', r'[\]a]'),
        (r'[\]\-\^\\]', r'[\]\-\^\\]'),
        (r'[\.]', r'[\.]'),
        ('[é]', '[é]'),
        ('[\x01]', r'[\U00000001]'),
        ('[\\\x01]', r'[\U00000001]'),
        (r'[a\-z]', r'[a\-z]'),
        ('[a^-z]', r'[a\^-z]'),
        ('[à-é]', '[à-é]'),
    ],
)
def test__translated(pattern: str, expected: str) -> None:
    """A whitelisted construct is written as PostgreSQL reads ICU's meaning of it."""
    assert to_postgresql(pattern) == expected


@pytest.mark.parametrize(
    ('pattern', 'refusal'),
    [
        ('', 'An empty pattern'),
        ('a\\', 'A trailing backslash'),
        ('[a\\', 'A trailing backslash'),
        (r'\p{L}', r'The escape \\p'),
        (r'\y', r'The escape \\y'),
        (r'\é', r'The escape \\é'),
        (r'\c1', r'\\c not followed by an ASCII letter'),
        (r'\x4', r'A malformed \\x'),
        (r'\x4g', r'A malformed \\x'),
        (r'\u12', r'A malformed \\u'),
        (r'\x{}', r'A malformed \\x\{...\}'),
        (r'\x{12', r'A malformed \\x\{...\}'),
        (r'\x{G}', r'A malformed \\x\{...\}'),
        (r'\x{00000041}', r'A malformed \\x\{...\}'),
        (r'a\08', r'A malformed \\0'),
        ('(a)\\\u0661', 'The escape \\\\\u0661'),
        ('\\\u00b2', 'The escape \\\\\u00b2'),
        ('(a)\\\u2460', 'The escape \\\\\u2460'),
        ('a{\u0661}', 'A brace that is not a bound'),
        ('(?<=a*)b', 'An unbounded quantifier inside a look-behind'),
        ('(?<!a+)b', 'An unbounded quantifier inside a look-behind'),
        ('(?<=a{2,})b', 'An unbounded quantifier inside a look-behind'),
        ('(?<=(?:a|b*))c', 'An unbounded quantifier inside a look-behind'),
        ('(?<=(?=a*))b', 'An unbounded quantifier inside a look-behind'),
        ('(?<1>a)', 'A malformed named group, or one inside a lookaround'),
        ('(?<>a)', 'A malformed named group, or one inside a lookaround'),
        ('(?<n>a)(?<n>b)', 'A second group named n'),
        (r'\0', r'A malformed \\0'),
        (r'\00', 'The character U\\+0000 cannot be searched for'),
        ('\x00', 'The character U\\+0000 cannot be searched for'),
        (r'\x{110000}', 'The character U\\+110000 cannot be searched for'),
        (r'\uD800', 'The character U\\+D800 cannot be searched for'),
        ('(a)\\1', 'A back reference'),
        ('(a)(?:b)\\1', 'A back reference'),
        ('(a)\\1\\Q0\\E', 'A back reference'),
        ('(a)\\12', 'A back reference'),
        ('\\1(a)', 'A back reference'),
        ('(a)(?=\\1)', 'A back reference'),
        ('(?<n>a)\\k<n>', 'A back reference'),
        ('\\k<n>', 'A back reference'),
        ('(?<n>a)\\kn', 'A back reference'),
        ('a(?#comment', 'An unclosed comment'),
        ('(?<n-a>b)', 'A malformed named group, or one inside a lookaround'),
        ('(?<n', 'A malformed named group, or one inside a lookaround'),
        ('(?=(?<n>a))', 'A malformed named group, or one inside a lookaround'),
        ('a(?i)bc', r'The group \(\?i\)'),
        ('(?>a)', r'The group \(\?>a'),
        ('(?x)a', r'The group \(\?x\)'),
        ('(a', 'An unclosed group'),
        ('a)', 'An unopened group'),
        ('x}y', 'An unescaped }'),
        ('*a', 'A quantifier with nothing to repeat'),
        ('a|*', 'A quantifier with nothing to repeat'),
        ('(?=a)*', 'A quantifier with nothing to repeat'),
        ('(?#comment)+a', 'A quantifier with nothing to repeat'),
        ('a|(?#comment)*', 'A quantifier with nothing to repeat'),
        ('a{2', 'A brace that is not a bound'),
        ('a{x}', 'A brace that is not a bound'),
        ('a{1,2,3}', 'A brace that is not a bound'),
        ('a{1,x}', 'A brace that is not a bound'),
        ('a{,2}', 'A brace that is not a bound'),
        ('a{٣}', 'A brace that is not a bound'),
        ('a{256}', 'A bound above 255'),
        ('a{1,256}', 'A bound above 255'),
        ('a{2,1}', 'A bound whose maximum is below its minimum'),
        ('a*+', 'A possessive quantifier'),
        ('a**', 'A quantifier on a quantifier'),
        ('a*?+', 'A quantifier on a quantifier'),
        ('a{2}{3}', 'A quantifier on a quantifier'),
        ('[:alpha:]', 'A set opening with \\[:'),
        ('[a&&b]', 'A set operation'),
        ('[a--b]', 'A set operation'),
        ('[[a]]', 'A nested set'),
        ('[[:word:]]', r'The POSIX class \[:word:\]'),
        ('[[:alpha]', r'The POSIX class \[::\]'),
        ('[\\d-z]', 'A range from a class or another range'),
        ('[a-c-e]', 'A range from a class or another range'),
        ('[[:alpha:]-z]', 'A range from a class or another range'),
        ('[a-\\d]', 'A range ending in a class'),
        ('[z-a]', 'A range that runs backwards'),
        ('[a^-!]', 'A range that runs backwards'),
        ('[\\b]', r'The escape \\b inside a set'),
        ('[abc', 'An unclosed set'),
        ('[', 'An unclosed set'),
    ],
)
def test__refused(pattern: str, refusal: str) -> None:
    """A construct off the whitelist is refused, naming it."""
    with pytest.raises(UnsupportedPatternError, match=refusal):
        to_postgresql(pattern)


@pytest.mark.parametrize(
    ('text', 'pattern', 'matches'),
    [
        ('x\r\n', '\r$', False),
        ('x\r\n', r'\r\Z', False),
        ('x\r', '\r$', True),
        ('x\r', r'x\Z', True),
        ('x\n', 'x$', True),
        ('x\r\n', 'x$', True),
        ('x\r\n', r'x\Z', True),
        ('x\r\n', 'x\r\n$', True),
        ('x\n\n', 'x$', False),
        ('x\r\r', 'x\r$', True),
        ('x\u2028', 'x$', True),
        ('x', 'x$', True),
    ],
)
def test__the_end_takes_cr_lf_as_one_terminator(text: str, pattern: str, matches: bool) -> None:
    """``$`` and ``\\Z`` match before a final terminator, and never between CR and LF.

    The translation's lookarounds, set and ``\\Z`` read alike in Python's engine and
    PostgreSQL's, which is what runs them here; each answer is ICU's, as MySQL gives it.
    """
    assert (re.search(to_postgresql(pattern), text) is not None) is matches


#: More digits than `int` reads by default (`sys.get_int_max_str_digits`).
_MANY_DIGITS = 5000


@pytest.mark.parametrize(
    'pattern',
    [
        'a{' + '1' * _MANY_DIGITS + '}',
        'a{1,' + '9' * _MANY_DIGITS + '}',
        'a{' + '0' * _MANY_DIGITS + '256}',
    ],
    ids=['minimum', 'maximum', 'zeros then too large'],
)
def test__a_bound_of_more_digits_than_int_reads_is_refused(pattern: str) -> None:
    """A bound is refused for its size without its digits being read as a number."""
    with pytest.raises(UnsupportedPatternError, match='A bound above 255'):
        to_postgresql(pattern)


def test__a_bound_led_by_zeros_is_its_value() -> None:
    """Leading zeros leave a bound its value, however many there are."""
    pattern = 'a{' + '0' * _MANY_DIGITS + '3,4}'
    assert to_postgresql(pattern) == pattern
    with pytest.raises(UnsupportedPatternError, match='maximum is below its minimum'):
        to_postgresql('a{3,' + '0' * _MANY_DIGITS + '2}')


@pytest.mark.parametrize(
    ('pattern', 'expected'),
    [
        ('(?-i)abc', True),
        ('a(?-i:b)c', True),
        ('(?s-i)a', True),
        ('(?-xi)a', True),
        ('\\(?-i)a', True),
        ('abc', False),
        ('(?i)abc', False),
        ('[[:upper:]]', False),
        ('(?:a-i)', False),
        ('a-i', False),
    ],
)
def test__may_tell_case_apart(pattern: str, expected: bool) -> None:
    """A pattern tells case apart only where a flag group turns i off."""
    assert icu_regex.may_tell_case_apart(pattern) is expected


@pytest.mark.parametrize('ascii_column', [True, False], ids=['ascii', 'not ascii'])
@pytest.mark.parametrize(
    ('pattern', 'expected'),
    [
        ('(?=a)b', '(?=a)b'),
        ('(?!a)b', '(?!a)b'),
        ('(?<=a)b', '(?<=a)b'),
        ('(?<!a)b', '(?<!a)b'),
        ('(?<=a{1,3}c?)b*', '(?<=a{1,3}c?)b*'),
        ('(?<=[A-Z]{2})-[0-9]', '(?<=[A-Z]{2})-[0-9]'),
        ('(?<=(a|bc))d', '(?<=(?:a|bc))d'),
        ('(?<!x)(a)(?=(b))', '(?<!x)(a)(?=(?:b))'),
    ],
)
def test__a_lookaround_is_translated_for_either_column(
    pattern: str, expected: str, ascii_column: bool
) -> None:
    """Bounded look-behind and look-ahead pass through the dialect alike on both columns."""
    dialect = sql_dialect.for_vendor('postgresql')
    assert dialect.regular_expression(pattern, ascii_column=ascii_column) == expected


@pytest.mark.parametrize(
    'pattern',
    ['ß', 'stra[ß]e', r'\u00df', r'\x{212A}', 'ﬁ', '[ﬁ]', '[a-ÿ]', '[\\x{100}-\\x{17F}]', 'İ'],
)
def test__a_character_icu_folds_onto_ascii_is_refused(pattern: str) -> None:
    """ICU matches ``ß`` with ``ss`` and the Kelvin sign with ``k``; ``~*`` does not."""
    with pytest.raises(UnsupportedPatternError, match='matches ASCII text in ICU alone'):
        to_postgresql(pattern)


@pytest.mark.parametrize(('digits', 'base'), [('', 10), ('٣', 10), ('8', 8), ('g', 16)])
def test__a_number_is_ascii_digits_of_its_base(digits: str, base: int) -> None:
    """A number is read from ASCII digits of its base alone, as ICU reads it."""
    with pytest.raises(UnsupportedPatternError, match='The number'):
        icu_regex._number(digits, base)


def test__a_folding_character_is_named_even_without_a_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A folding character Python's database has no name for is still refused."""
    monkeypatch.setattr(icu_regex, 'ASCII_FOLDING_CHARACTERS', frozenset('\U000f0000'))
    with pytest.raises(UnsupportedPatternError, match='the character matches ASCII'):
        to_postgresql('\U000f0000')


def test__the_folding_characters_are_those_unicode_folds_onto_ascii() -> None:
    """The refused characters are those whose case folding, lower or upper case holds ASCII."""
    found = frozenset(
        char
        for char in map(chr, range(0x80, sys.maxunicode + 1))
        if any(c.isascii() for c in char.casefold() + char.lower() + char.upper())
    )
    assert found == icu_regex.ASCII_FOLDING_CHARACTERS, unicodedata.unidata_version


#: The characters the random patterns are made of: the syntax, ASCII digits and letters,
#: and characters outside ASCII that are digits, controls or fold onto ASCII.
_FUZZ_ALPHABET = [
    *'()[]{}\\^$.|*+?-:=!<>#,0123456789aAbBcdDeEfkKnQrsStuUvwWxXyzZ&_ ',
    *'\u00b2\u0661\u2460\u00df\u212a\x00\x7f\u0085\u00e9\u0663',
]


def test__the_translation_raises_nothing_but_a_refusal() -> None:
    """Every pattern is translated or refused; none raises another error."""
    rng = random.Random(20261218)
    unexpected = []
    for _ in range(20000):
        pattern = ''.join(rng.choice(_FUZZ_ALPHABET) for _ in range(rng.randint(1, 12)))
        try:
            to_postgresql(pattern)
        except UnsupportedPatternError:
            pass
        except Exception as error:
            unexpected.append((pattern, repr(error)))
    assert unexpected == []
