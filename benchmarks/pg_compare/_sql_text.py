"""Take a schema's own qualification out of a definition the server wrote.

The text is read token by token as PostgreSQL's lexer reads it, so that only an identifier
that is the schema's name and is followed by a dot loses the two: a string literal
(``'...'``, with ``E'...'``'s backslash escapes), a quoted identifier (``"..."``), a
dollar-quoted body (``$tag$...$tag$``) and a longer word that ends in the schema's name
are kept as they are.

What the identifier names is not read: every identifier spelled as the schema's name and
followed by a dot is taken out, whether it qualifies a name with the schema or is a table,
an alias or any other name that qualifies the next. So in a schema ``a``, a view's
``a.x`` over a table aliased ``a`` loses its ``a.`` as a schema's qualification would,
and in a schema of another name keeps it.
"""

from __future__ import annotations

import re

#: A word: an identifier or keyword as the lexer reads one, or a number's run of digits
#: and letters, which never starts an identifier.
_WORD = re.compile(r'[A-Za-z_\u0080-\U0010ffff][A-Za-z0-9_$\u0080-\U0010ffff]*|[0-9][A-Za-z0-9_]*')

#: The opening of a dollar-quoted body: ``$``, an optional tag, ``$``.
_DOLLAR = re.compile(r'\$(?:[A-Za-z_\u0080-\U0010ffff][A-Za-z0-9_\u0080-\U0010ffff]*)?\$')

#: The words that make the string literal after them one with backslash escapes.
_ESCAPE_PREFIXES = ('E', 'e')


def _literal_end(text: str, start: int, *, backslashes: bool) -> int:
    """Return where a string literal opening at `start` ends, past its closing quote."""
    position = start + 1
    while position < len(text):
        char = text[position]
        if backslashes and char == '\\':
            position += 2
        elif char == "'":
            if text.startswith("'", position + 1):
                position += 2
            else:
                return position + 1
        else:
            position += 1
    return len(text)


def _quoted_end(text: str, start: int) -> int:
    """Return where a quoted identifier opening at `start` ends, past its closing quote."""
    position = start + 1
    while position < len(text):
        if text[position] == '"':
            if text.startswith('"', position + 1):
                position += 2
                continue
            return position + 1
        position += 1
    return len(text)


def _token_end(text: str, start: int, previous: str) -> int:
    """Return where the token starting at `start` ends.

    Parameters:
        text: The definition.
        start: Where the token starts.
        previous: The token just before it, with nothing between them, or empty.

    Returns:
        The position just past the token.
    """
    char = text[start]
    if char == "'":
        return _literal_end(text, start, backslashes=previous in _ESCAPE_PREFIXES)
    if char == '"':
        return _quoted_end(text, start)
    if char == '$' and (opening := _DOLLAR.match(text, start)) is not None:
        closing = text.find(opening.group(), opening.end())
        return len(text) if closing < 0 else closing + len(opening.group())
    if (word := _WORD.match(text, start)) is not None:
        return word.end()
    return start + 1


def unqualified(text: str, quoted_schema: str) -> str:
    """Take a schema's own qualification out of a definition.

    Parameters:
        text: The definition, as the server wrote it.
        quoted_schema: The schema's name as ``quote_ident`` writes it.

    Returns:
        The text with each identifier that is `quoted_schema`, and the dot after it,
        removed; string literals, quoted identifiers other than the schema's and
        dollar-quoted bodies are left whole.
    """
    pieces = []
    position = 0
    previous = ''
    while position < len(text):
        end = _token_end(text, position, previous)
        piece = text[position:end]
        if piece == quoted_schema and text.startswith('.', end):
            end += 1
            piece = ''
        pieces.append(piece)
        previous = piece
        position = end
    return ''.join(pieces)
