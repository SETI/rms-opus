################################################################################
#
# tools/icu_regex.py
#
# Regular expressions in ICU's syntax, written as PostgreSQL reads them.
#
################################################################################

r"""Regular expressions in ICU's syntax, written in PostgreSQL's, or refused.

A string search's regular expression is written in the syntax of ICU, and the help page
says so. MySQL's ``RLIKE`` runs ICU itself. PostgreSQL runs its own engine, whose
syntax (the "advanced regular expressions" of its documentation) reads many of the same
characters differently: ``\b`` is a backspace there and a word boundary in ICU, ``.``
matches a line terminator there and not in ICU, and ``\p{L}`` is an error there. So a
pattern is translated, construct by construct, from a whitelist of the constructs whose
PostgreSQL form selects the same values, and `to_postgresql` refuses any other with
`UnsupportedPatternError`. Nothing outside the whitelist reaches the server with a meaning
of its own.

The comparison it is translated for is a case-insensitive one (MySQL's ``RLIKE`` under a
``_ci`` collation, PostgreSQL's ``~*``) of a column holding nothing but ASCII text.
Translated:

- ``.``, any character but a line terminator, is the set of every character but ICU's
  line terminators (LF, VT, FF, CR, NEL, LS and PS).
- ``$`` and ``\Z``, the end of the text or the place before a final line terminator,
  are a lookahead for an optional terminator (CR LF, an LF that no CR precedes, or one
  of the other line terminators) and the end, so that CR LF is one terminator, as in
  ICU; ``\z``, the end, is ``\Z``.
- ``\b`` and ``\B``, a word boundary and its opposite, are ``\y`` and ``\Y``.
- ``\v``, a vertical space, is the set of the line terminators.
- ``\xhh`` (exactly two hexadecimal digits), ``\x{h...}`` (one to seven), ``\uhhhh``,
  ``\Uhhhhhhhh`` and ``\0ooo`` (one to three octal digits, a third only while the value
  stays at most 0377) are the character they name, written ``\Uhhhhhhhh``; so is a
  character that is not printable.
- A named group, ``(?<name>...)``, is a capturing group; a capturing group inside a
  lookaround, which PostgreSQL does not capture, is written as a non-capturing one.
- ``\Q...\E`` is its characters, each escaped; a comment, ``(?#...)``, is dropped, and a
  quantifier after it repeats what came before it.
- ``(?i)`` at the very start is dropped, since the comparison ignores case already, and
  ``(?-i)`` there is ``(?c)``.
- ``[:punct:]`` inside a set is the ASCII characters ICU counts as punctuation, which
  leaves out ``$+<=>^`|~``, which POSIX's class holds.

Passed through as they are, since both engines read them alike: literal characters,
``^``, ``|``, the groups ``(...)`` and ``(?:...)``, the lookarounds ``(?=``, ``(?!``,
``(?<=`` and ``(?<!``, the quantifiers ``*``, ``+``, ``?`` and ``{m,n}`` (bounds up to
255) and their lazy forms, the escapes ``\d \D \w \W \s
\S \A \t \n \r \f \a \e``, ``\cX`` for an ASCII letter, an escaped character that is
neither a letter nor a digit, and the sets ``[...]`` and ``[^...]`` with ranges, those
escapes and the POSIX classes ``alpha digit alnum upper lower space xdigit blank cntrl
print graph`` inside them.

Refused: the possessive quantifiers and atomic groups, every other ``(?`` form (inline
flags anywhere else, flag groups, ``(?x)``), the escapes ``\p \P \h \H \R \V \X \G \K
\N`` and every other letter or digit escape ICU and PostgreSQL read differently or not at
all (ICU reads ``\y`` or ``\m`` as the letter, PostgreSQL as a constraint), an escaped
letter or digit outside ASCII, back references (numbered, ``\N``, or named,
``\k<name>``), a bound above 255 or a maximum below its minimum, ``\0`` with no octal
digit, ``\x{...}`` with more than seven digits, a quantifier without an upper bound
inside a look-behind (ICU requires a look-behind of bounded length), a group name that
does not begin with an ASCII letter or that an earlier group has, a named group inside a
lookaround, an unescaped ``}`` (an error in ICU; an unescaped ``]`` is the character),
nested sets and set operations (``&&``, ``--``, ``[a-z-[aeiou]]``), ``\b`` inside a
set (a backspace in PostgreSQL, refused by ICU), a set that opens with ``[:``, the POSIX
classes not listed above, and an empty pattern, which MySQL refuses.

Refused, too: a pattern naming a character outside ASCII whose case mapping reaches ASCII
(`ASCII_FOLDING_CHARACTERS`), literally, by an escape or inside a range. ICU folds the
case of whole strings, so ``ß`` matches ``ss`` and the Kelvin sign ``k``; PostgreSQL's
``~*`` on a ``COLLATE "C"`` column folds ASCII letters alone, one character at a time.

A back reference is refused for the time it can take. PostgreSQL's engine matches one by
backtracking, and a short pattern with a few of them can hold a search for more than a
minute over a column of short texts, with nothing to stop it but the statement's time
limit (``settings.SEARCH_REGEX_TIME_LIMIT``), which fails the search; MySQL stops each
match at its ``regexp_time_limit`` and fails the search.
"""

import re
import unicodedata
from dataclasses import dataclass, field

#: ICU's line terminators but the line feed, as PostgreSQL writes them inside a set.
_LINE_TERMINATORS_BUT_LF = r'\v\f\r\u0085\u2028\u2029'

#: ICU's line terminators, as PostgreSQL writes them inside a set.
_LINE_TERMINATORS = r'\n' + _LINE_TERMINATORS_BUT_LF

#: ICU's ``.``: any character but a line terminator.
_ANY_BUT_LINE_TERMINATOR = f'[^{_LINE_TERMINATORS}]'

#: ICU's ``$`` and ``\Z``: the end of the text, or the place before a final line
#: terminator. CR LF is one terminator, so the place between its CR and its LF is neither.
_END = rf'(?=(?:\r\n|(?<!\r)\n|[{_LINE_TERMINATORS_BUT_LF}])?\Z)'

#: The digits ICU reads in a bound and a numeric escape: ASCII's alone.
_DIGITS = frozenset('0123456789')
_HEX_DIGITS = frozenset('0123456789abcdefABCDEF')
_OCTAL_DIGITS = frozenset('01234567')

#: The most hexadecimal digits ICU reads in ``\x{...}``.
_MAX_HEX_BRACE_DIGITS = 7

#: The largest character ``\0ooo`` names in ICU.
_MAX_OCTAL = 0o377

#: The letters a group name may begin with in ICU; the rest of it may hold digits too.
_NAME_START = frozenset('abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ')

#: The characters an escaped literal is escaped for, outside a set.
_SPECIAL = frozenset('.^$|?*+()[]{}\\')

#: The escapes outside a set that both engines read alike.
_SAME_ESCAPES = frozenset('dDwWsSAtnrfae')

#: The escapes inside a set that both engines read alike.
_SAME_SET_ESCAPES = frozenset('dDwWsStnrfae')

#: The ASCII characters ICU's ``[:punct:]`` holds, escaped for a PostgreSQL set.
_ICU_ASCII_PUNCTUATION = r'!"#%&' + "'" + r'()*,\-./:;?@\[\\\]_{}'

#: The POSIX classes both engines give the same ASCII members.
_SAME_POSIX_CLASSES = frozenset(
    ('alpha', 'digit', 'alnum', 'upper', 'lower', 'space', 'xdigit', 'blank', 'cntrl', 'print')
) | {'graph'}

#: The largest bound PostgreSQL takes in ``{m,n}``.
_MAX_BOUND = 255

#: A flag group that turns ``i`` off, such as ``(?-i)``, ``(?-i:`` or ``(?s-i)``.
_CASE_FLAG_OFF = re.compile(r'\(\?[A-Za-z]*-[A-Za-z]*i')

#: The characters outside ASCII whose full case folding, lower case or upper case holds an
#: ASCII character, by Python's Unicode database. A pattern naming one is refused: ICU
#: matches ``ß`` with ``ss``, the long s with ``s`` and the Kelvin sign with ``k``, which
#: PostgreSQL's ``~*`` does not.
ASCII_FOLDING_CHARACTERS = frozenset(
    chr(code_point)
    for code_point in (
        0x00DF,  # LATIN SMALL LETTER SHARP S
        0x0130,  # LATIN CAPITAL LETTER I WITH DOT ABOVE
        0x0131,  # LATIN SMALL LETTER DOTLESS I
        0x0149,  # LATIN SMALL LETTER N PRECEDED BY APOSTROPHE
        0x017F,  # LATIN SMALL LETTER LONG S
        0x01F0,  # LATIN SMALL LETTER J WITH CARON
        0x1E96,  # LATIN SMALL LETTER H WITH LINE BELOW
        0x1E97,  # LATIN SMALL LETTER T WITH DIAERESIS
        0x1E98,  # LATIN SMALL LETTER W WITH RING ABOVE
        0x1E99,  # LATIN SMALL LETTER Y WITH RING ABOVE
        0x1E9A,  # LATIN SMALL LETTER A WITH RIGHT HALF RING
        0x1E9E,  # LATIN CAPITAL LETTER SHARP S
        0x212A,  # KELVIN SIGN
        0xFB00,  # LATIN SMALL LIGATURE FF
        0xFB01,  # LATIN SMALL LIGATURE FI
        0xFB02,  # LATIN SMALL LIGATURE FL
        0xFB03,  # LATIN SMALL LIGATURE FFI
        0xFB04,  # LATIN SMALL LIGATURE FFL
        0xFB05,  # LATIN SMALL LIGATURE LONG S T
        0xFB06,  # LATIN SMALL LIGATURE ST
    )
)


class UnsupportedPatternError(ValueError):
    """A regular expression holds a construct PostgreSQL would read differently.

    The message names the construct.
    """


def _number(digits: str, base: int) -> int:
    """Return the value of digits already checked to be ASCII digits of the base.

    `int` reads any Unicode digit, and ICU reads ASCII's alone, so every number the
    translation reads goes through here, after its digits were checked against
    `_DIGITS`, `_HEX_DIGITS` or `_OCTAL_DIGITS`.

    Raises:
        UnsupportedPatternError: If there are no digits, or one is not an ASCII digit of
            the base.
    """
    allowed = {8: _OCTAL_DIGITS, 10: _DIGITS, 16: _HEX_DIGITS}[base]
    if not digits or not set(digits) <= allowed:
        raise UnsupportedPatternError(f'The number {digits!r}')
    return int(digits, base)


def _bound(digits: str) -> int:
    """Return the value of a bound's ASCII digits, or `_MAX_BOUND` + 1 for any bound above it.

    A bound above `_MAX_BOUND` is refused whatever its value, so the digits of one are not
    read: `int` refuses more digits than `sys.get_int_max_str_digits` allows.

    Raises:
        UnsupportedPatternError: If there are no digits, or one is not an ASCII digit.
    """
    significant = digits.lstrip('0') or digits[:1]
    if len(significant) > len(str(_MAX_BOUND)):
        return _MAX_BOUND + 1
    return _number(significant, 10)


def _code_point(value: int) -> str:
    """Return a character's PostgreSQL escape, ``\\Uhhhhhhhh``.

    Raises:
        UnsupportedPatternError: If the value is not a character PostgreSQL text can hold
            (NUL, a surrogate or beyond U+10FFFF), or is one ICU folds onto ASCII.
    """
    if value == 0 or value > 0x10FFFF or 0xD800 <= value <= 0xDFFF:
        raise UnsupportedPatternError(f'The character U+{value:04X} cannot be searched for')
    _check_character(chr(value))
    return f'\\U{value:08X}'


def _check_character(char: str) -> None:
    """Refuse a character ICU's case folding would match with ASCII text.

    Raises:
        UnsupportedPatternError: If the character is in `ASCII_FOLDING_CHARACTERS`.
    """
    if char in ASCII_FOLDING_CHARACTERS:
        raise UnsupportedPatternError(
            f'{unicodedata.name(char, "the character")} matches ASCII text in ICU alone'
        )


def _literal(char: str) -> str:
    """Return a literal character as PostgreSQL writes it.

    A printable ASCII character is itself; any other printable character is itself after
    `_check_character` has passed it; a character that is not printable is its escape.
    """
    if char.isascii() and char.isprintable():
        return char
    if char.isprintable():
        _check_character(char)
        return char
    return _code_point(ord(char))


@dataclass
class _Translator:
    """One pattern's translation, read left to right.

    Attributes:
        pattern: The ICU pattern.
        position: Where the reading has got to.
        out: The PostgreSQL pattern so far, in pieces.
        names: The names of the named groups opened so far.
        open_groups: For each group open at the position, outermost first, what it is:
            ``group`` (capturing or not), ``look`` (a lookahead) or ``behind`` (a
            look-behind).
        lookarounds: How many lookarounds are open at the position.
        lookbehinds: How many of them are look-behinds.
        operand: Whether the last piece is one a quantifier may follow.
    """

    pattern: str
    position: int = 0
    out: list[str] = field(default_factory=list)
    names: set[str] = field(default_factory=set)
    open_groups: list[str] = field(default_factory=list)
    lookarounds: int = 0
    lookbehinds: int = 0
    operand: bool = False

    def at(self, offset: int = 0) -> str:
        """Return the character at an offset from the position, or '' past the end."""
        index = self.position + offset
        return self.pattern[index] if index < len(self.pattern) else ''

    def translate(self) -> str:
        """Return the PostgreSQL pattern.

        Raises:
            UnsupportedPatternError: If the pattern holds a construct off the whitelist.
        """
        if not self.pattern:
            raise UnsupportedPatternError('An empty pattern')
        if self.pattern.startswith('(?-i)'):
            self.out.append('(?c)')
            self.position = 5
        elif self.pattern.startswith('(?i)'):
            self.position = 4
        while self.position < len(self.pattern):
            char = self.at()
            if char == '\\':
                self.escape()
            elif char == '[':
                self.out.append(self.bracket())
                self.operand = True
            elif char == '(':
                self.open_group()
            elif char == ')':
                self.close_group()
            elif char in '*+?{':
                self.quantifier()
            else:
                self.position += 1
                self.operand = char not in '^$|'
                if char == '.':
                    self.out.append(_ANY_BUT_LINE_TERMINATOR)
                elif char == '$':
                    self.out.append(_END)
                elif char in '^|':
                    self.out.append(char)
                elif char == ']':
                    self.out.append('\\]')
                elif char == '}':
                    raise UnsupportedPatternError('An unescaped }')
                else:
                    self.out.append(_literal(char))
        if self.open_groups:
            raise UnsupportedPatternError('An unclosed group')
        return ''.join(self.out)

    def escape(self) -> None:
        """Translate the escape at the position, outside a set."""
        letter = self.at(1)
        if not letter:
            raise UnsupportedPatternError('A trailing backslash')
        self.position += 2
        self.operand = True
        if letter == 'b':
            self.out.append(r'\y')
        elif letter == 'B':
            self.out.append(r'\Y')
        elif letter == 'z':
            self.out.append(r'\Z')
        elif letter == 'Z':
            self.out.append(_END)
            self.operand = False
        elif letter == 'v':
            self.out.append(f'[{_LINE_TERMINATORS}]')
        elif letter in _SAME_ESCAPES:
            self.out.append('\\' + letter)
        elif letter == 'c':
            control = self.at()
            if not (control.isascii() and control.isalpha()):
                raise UnsupportedPatternError(r'\c not followed by an ASCII letter')
            self.out.append('\\c' + control)
            self.position += 1
        elif letter in 'xuU0':
            self.out.append(self.code_point_escape(letter))
        elif letter in _DIGITS or letter == 'k':
            raise UnsupportedPatternError('A back reference')
        elif letter == 'Q':
            self.quoted()
        elif letter.isalnum():
            raise UnsupportedPatternError(f'The escape \\{letter}')
        elif letter.isascii() and letter.isprintable():
            self.out.append('\\' + letter)
        else:
            self.out.append(_literal(letter))

    def code_point_escape(self, letter: str) -> str:
        """Return the character a ``\\x``, ``\\u``, ``\\U`` or ``\\0`` escape names.

        The position is just after the letter, and is moved past the escape's digits.
        ``\\x{...}`` takes one to seven hexadecimal digits. ``\\0`` takes one to three octal
        digits, as ICU reads them: a third digit only while the value stays at most 0377,
        so ``\\0400`` is ``\\040`` and the character ``0``.
        """
        if letter == 'x' and self.at() == '{':
            end = self.pattern.find('}', self.position)
            digits = self.pattern[self.position + 1 : end] if end >= 0 else ''
            if not digits or len(digits) > _MAX_HEX_BRACE_DIGITS or not set(digits) <= _HEX_DIGITS:
                raise UnsupportedPatternError(r'A malformed \x{...}')
            self.position = end + 1
            return _code_point(_number(digits, 16))
        if letter == '0':
            start = self.position
            value = 0
            while self.position - start < 3 and self.at() in _OCTAL_DIGITS:
                longer = value * 8 + _number(self.at(), 8)
                if longer > _MAX_OCTAL:
                    break
                value = longer
                self.position += 1
            if self.position == start:
                raise UnsupportedPatternError(r'A malformed \0')
            return _code_point(value)
        width = {'x': 2, 'u': 4, 'U': 8}[letter]
        digits = self.pattern[self.position : self.position + width]
        if len(digits) != width or not set(digits) <= _HEX_DIGITS:
            raise UnsupportedPatternError(f'A malformed \\{letter}')
        self.position += width
        return _code_point(_number(digits, 16))

    def quoted(self) -> None:
        """Translate ``\\Q...\\E``, or ``\\Q`` to the end, as escaped characters."""
        end = self.pattern.find('\\E', self.position)
        text = self.pattern[self.position :] if end < 0 else self.pattern[self.position : end]
        self.position = len(self.pattern) if end < 0 else end + 2
        for char in text:
            self.out.append('\\' + char if char in _SPECIAL else _literal(char))
        self.operand = bool(text)

    def open_group(self) -> None:
        """Translate the group opening at the position.

        A named group's name is an ASCII letter followed by ASCII letters and digits, as
        ICU requires, and is not one an earlier group has. A comment, ``(?#...)``, is
        dropped, and a quantifier after it repeats what came before it, as in ICU.
        """
        position = self.position
        if self.pattern.startswith('(?#', position):
            end = self.pattern.find(')', position)
            if end < 0:
                raise UnsupportedPatternError('An unclosed comment')
            self.position = end + 1
            return
        self.operand = False
        if self.pattern.startswith('(?:', position):
            self.out.append('(?:')
            self.open_groups.append('group')
            self.position += 3
        elif self.pattern.startswith(('(?=', '(?!'), position):
            self.out.append(self.pattern[position : position + 3])
            self.open_groups.append('look')
            self.lookarounds += 1
            self.position += 3
        elif self.pattern.startswith(('(?<=', '(?<!'), position):
            self.out.append(self.pattern[position : position + 4])
            self.open_groups.append('behind')
            self.lookarounds += 1
            self.lookbehinds += 1
            self.position += 4
        elif self.pattern.startswith('(?<', position):
            end = self.pattern.find('>', position)
            name = self.pattern[position + 3 : end] if end >= 0 else ''
            if (
                not name
                or name[0] not in _NAME_START
                or not (name.isascii() and name.isalnum())
                or self.lookarounds
            ):
                raise UnsupportedPatternError('A malformed named group, or one inside a lookaround')
            if name in self.names:
                raise UnsupportedPatternError(f'A second group named {name}')
            self.names.add(name)
            self.capture()
            self.position = end + 1
        elif self.pattern.startswith('(?', position):
            raise UnsupportedPatternError(f'The group {self.pattern[position : position + 4]}')
        else:
            self.capture()
            self.position += 1

    def capture(self) -> None:
        """Open a capturing group, which inside a lookaround PostgreSQL does not capture."""
        self.out.append('(?:' if self.lookarounds else '(')
        self.open_groups.append('group')

    def close_group(self) -> None:
        """Translate the ``)`` at the position."""
        if not self.open_groups:
            raise UnsupportedPatternError('An unopened group')
        kind = self.open_groups.pop()
        if kind in ('look', 'behind'):
            self.lookarounds -= 1
        if kind == 'behind':
            self.lookbehinds -= 1
        self.out.append(')')
        self.position += 1
        # PostgreSQL refuses to repeat a lookaround, which is a constraint there.
        self.operand = kind not in ('look', 'behind')

    def quantifier(self) -> None:
        """Translate the quantifier at the position, with its lazy mark.

        Inside a look-behind a quantifier without an upper bound (``*``, ``+``, ``{m,}``)
        is refused: ICU requires a look-behind's length to be bounded.
        """
        if not self.operand:
            raise UnsupportedPatternError('A quantifier with nothing to repeat')
        if self.lookbehinds and self.unbounded_quantifier():
            raise UnsupportedPatternError('An unbounded quantifier inside a look-behind')
        if self.at() == '{':
            end = self.pattern.find('}', self.position)
            body = self.pattern[self.position + 1 : end] if end >= 0 else ''
            bounds = body.split(',')
            if (
                end < 0
                or len(bounds) > 2
                or not bounds[0]
                or not set(bounds[0]) <= _DIGITS
                or (len(bounds) == 2 and not set(bounds[1]) <= _DIGITS)
            ):
                raise UnsupportedPatternError('A brace that is not a bound')
            if any(bound and _bound(bound) > _MAX_BOUND for bound in bounds):
                raise UnsupportedPatternError(f'A bound above {_MAX_BOUND}')
            if len(bounds) == 2 and bounds[1] and _bound(bounds[1]) < _bound(bounds[0]):
                raise UnsupportedPatternError('A bound whose maximum is below its minimum')
            self.out.append(self.pattern[self.position : end + 1])
            self.position = end + 1
        else:
            self.out.append(self.at())
            self.position += 1
        if self.at() == '+':
            raise UnsupportedPatternError('A possessive quantifier')
        if self.at() == '?':
            self.out.append('?')
            self.position += 1
        if self.at() and self.at() in '*+?{':
            raise UnsupportedPatternError('A quantifier on a quantifier')
        self.operand = False

    def unbounded_quantifier(self) -> bool:
        """Return whether the quantifier at the position repeats without an upper bound."""
        if self.at() in ('*', '+'):
            return True
        if self.at() != '{':
            return False
        end = self.pattern.find('}', self.position)
        return end >= 0 and self.pattern[end - 1] == ','

    def bracket(self) -> str:
        """Return the set opening at the position, moving past it."""
        out = ['[']
        self.position += 1
        if self.at() == ':':
            raise UnsupportedPatternError('A set opening with [:')
        if self.at() == '^':
            out.append('^')
            self.position += 1
        first = True
        # The code point of the last single character, which a following '-' may make the
        # start of a range.
        previous: int | None = None
        while self.position < len(self.pattern):
            char = self.at()
            if char == ']' and not first:
                self.position += 1
                out.append(']')
                return ''.join(out)
            first = False
            if char == '[':
                out.append(self.posix_class())
                previous = None
                continue
            if self.pattern.startswith(('&&', '--'), self.position):
                raise UnsupportedPatternError('A set operation')
            if char == '-' and self.at(1) not in ('', ']') and out[-1] not in ('[', '^'):
                if previous is None:
                    raise UnsupportedPatternError('A range from a class or another range')
                self.position += 1
                text, end = self.set_member()
                if end is None:
                    raise UnsupportedPatternError('A range ending in a class')
                _check_range(previous, end)
                out.append('-' + text)
                previous = None
                continue
            text, previous = self.set_member()
            out.append(text)
        raise UnsupportedPatternError('An unclosed set')

    def posix_class(self) -> str:
        """Return the POSIX class at the position, inside a set, moving past it."""
        if not self.pattern.startswith('[:', self.position):
            raise UnsupportedPatternError('A nested set')
        end = self.pattern.find(':]', self.position)
        name = self.pattern[self.position + 2 : end] if end >= 0 else ''
        self.position = end + 2
        if name == 'punct':
            return _ICU_ASCII_PUNCTUATION
        if name in _SAME_POSIX_CLASSES:
            return f'[:{name}:]'
        raise UnsupportedPatternError(f'The POSIX class [:{name}:]')

    def set_member(self) -> tuple[str, int | None]:
        """Return one member of a set, and its code point when it is a single character.

        The position moves past the member, a character or an escape.
        """
        char = self.at()
        if char != '\\':
            self.position += 1
            if char == '-' or char in '[]\\^':
                return '\\' + char, ord(char)
            return _literal(char), ord(char)
        letter = self.at(1)
        if not letter:
            raise UnsupportedPatternError('A trailing backslash')
        self.position += 2
        if letter in _SAME_SET_ESCAPES:
            return '\\' + letter, None
        if letter in 'xuU0':
            text = self.code_point_escape(letter)
            # The escape is _code_point's, a backslash, U and eight hexadecimal digits.
            return text, _number(text[2:], 16)
        if letter.isalnum():
            raise UnsupportedPatternError(f'The escape \\{letter} inside a set')
        if letter.isascii() and letter.isprintable():
            return '\\' + letter, ord(letter)
        return _literal(letter), ord(letter)


def _check_range(start: int, end: int) -> None:
    """Refuse a range that holds a character of `ASCII_FOLDING_CHARACTERS`.

    Raises:
        UnsupportedPatternError: If it holds one, or if it runs backwards, which ICU refuses.
    """
    if start > end:
        raise UnsupportedPatternError('A range that runs backwards')
    for char in ASCII_FOLDING_CHARACTERS:
        if start <= ord(char) <= end:
            _check_character(char)


def to_postgresql(pattern: str) -> str:
    """Return an ICU regular expression as PostgreSQL's engine reads it, or refuse it.

    The result selects, under ``~*``, the ASCII values ICU's pattern selects under a
    case-insensitive match.

    Parameters:
        pattern: The pattern, in ICU's syntax.

    Returns:
        The pattern in PostgreSQL's syntax.

    Raises:
        UnsupportedPatternError: If the pattern holds a construct off the whitelist, naming it.
    """
    return _Translator(pattern).translate()


def may_tell_case_apart(pattern: str) -> bool:
    """Return whether an ICU pattern may tell apart values that differ only in case.

    OPUS matches a pattern with case ignored, and a pattern tells case apart only where a
    flag group turns ``i`` off: ``(?-i)``, ``(?-i:...)``, ``(?s-i)`` or the like.
    `to_postgresql` accepts one such group, ``(?-i)`` at the very start, and writes it
    ``(?c)``. The text is searched for ``(?``, flag letters, ``-`` and flag letters
    ending in ``i`` without being parsed, so a pattern holding that text escaped, as
    ``\\(?-i)``, is counted too.

    Parameters:
        pattern: The pattern, in ICU's syntax.

    Returns:
        Whether the pattern holds such a flag group.
    """
    return _CASE_FLAG_OFF.search(pattern) is not None
