# This file should only be used with "source"
#
# The dump and the load of one OPUS schema on PostgreSQL, which dump_db.sh and load_db.sh
# run when deploy.env's OPUS_DB_BRAND is PostgreSQL; on MySQL they run mysqldump and mysql.
#
# A PostgreSQL OPUS database is a schema inside the database OPUS_DB_DATABASE names, on
# each server, so what moves between servers is one schema: its tables and rows, its
# keys and indexes, the obs_general view, its enum types, its identity columns' sequences
# and the ICU collation the schema holds for case- and accent-insensitive text, all of
# which pg_dump writes for a schema it is asked for. The dump is pg_dump's custom-format
# archive. The load creates the schema on the second server under the name it is given,
# owned by the account that loads it (OPUS_DB_USER), with no grants: that account is the
# one OPUS serves as, and owning the tables is what lets it refresh their statistics.
#
# The programs are PostgreSQL's own client programs -- pg_dump, pg_restore and psql --
# found on PATH. The second server runs the first's major version or a later one, and
# the client programs are of a major version no earlier than the first server's and no
# later than the second's: pg_dump dumps no server later than itself, and a server
# refuses settings pg_restore's script writes for a later major version than its own.
# The client programs of the second server's major version serve.
#
# Defines these functions and runs nothing, so a test can source it.
#
# postgresql_password_file
#     Writes OPUS_DB_USER and OPUS_DB_PASSWORD into a password file of libpq's form, made
#     by mktemp (mode 0600) in TMPDIR or the system's temporary directory, exports
#     PGPASSFILE naming it, unsets PGPASSWORD, which libpq would read first, and removes
#     the file when the calling shell exits. The password reaches no command line and no
#     log. Returns 1, saying so, when the file cannot be made.
#
# postgresql_dbname
#     Prints the connection option every client program is given for OPUS_DB_DATABASE:
#     dbname= and the name in single quotes, a backslash and a single quote in it
#     escaped by a backslash. A client program reads a --dbname holding "=", or starting
#     postgresql:// or postgres://, as a connection string rather than a name; as the
#     quoted value of dbname= in one, every name is read as the name it is.
#
# postgresql_schema_name_is_usable <schema>
#     Returns 0 when the name is one the import can open a schema by: 1 to 63 ASCII
#     letters, digits and underscores, which is the import's rule for an identifier and
#     within the bytes PostgreSQL keeps of a name. Otherwise prints that it is not, and
#     the rule, and returns 1.
#
# postgresql_schema_pattern <schema>
#     Prints the schema's name as a pattern pg_dump --schema matches exactly: inside
#     double quotes, where letters keep their case and no character is a wildcard, with a
#     double quote in the name doubled.
#
# dump_postgresql_schema <schema> <dump file>
#     Dumps the schema of OPUS_DB_DATABASE on OPUS_DB_HOST into the file, in one
#     consistent snapshot. pg_dump holds a share lock on every table it dumps until it
#     ends, so DDL on the schema meanwhile waits for it rather than spoiling it. Returns
#     pg_dump's status.
#
# dumped_postgresql_schema <dump file>
#     Prints the name of the one schema the archive holds. The archive's table of
#     contents gives the schema's entry, but writes its name and its owner's with a
#     space between and neither quoted, so the name is read from the CREATE SCHEMA
#     pg_restore writes for that entry alone, where it is an identifier: bare, or in
#     double quotes with a double quote in it doubled. Returns 1, saying so on standard
#     error, when the archive cannot be read, does not hold exactly one schema, or does
#     not restore that entry to one CREATE SCHEMA on one line.
#
# postgresql_schema_exists <host> <schema>
#     Returns 0 when OPUS_DB_DATABASE on the host has the schema, 1 when it does not, and
#     2, saying so, when the server cannot be asked.
#
# postgresql_major <version text>
#     Prints the major version a server's or a client's version text names: the digits
#     that start it, or that follow "(PostgreSQL) " as a client's --version writes it.
#     Returns 1 when there are none.
#
# postgresql_versions_fit <dump file> <host>
#     Returns 0 when the host can load the archive with the pg_restore on PATH: the host
#     runs the major version the archive was dumped from (pg_restore --list's "Dumped
#     from database version") or a later one, and pg_restore's major version is no later
#     than the host's, since the script it writes sets parameters of its own major
#     version, which an older server refuses. Returns 1, saying which fails and what
#     would serve, when either does not hold, and 2, saying so, when the archive, the
#     client or the server cannot say its version.
#
# rename_schema_in_restore_script <source schema> <target schema>
#     A filter from pg_restore's script of a one-schema archive to psql. It reads the
#     script as psql does: statements, the single-quoted literals in them (a doubled
#     quote is one quote of the text, and in an E'' literal so is any character after a
#     backslash), their dollar-quoted bodies and quoted identifiers, each of which may
#     run over several lines, comments, psql's backslash commands, and the rows of a
#     COPY, which follow a line that starts a statement with COPY and ends it with
#     FROM stdin;. It names the target schema wherever the script names the source
#     schema as one: CREATE SCHEMA, and every name it qualifies, as a bare or a quoted
#     identifier, in a statement; and inside a literal only where pg_restore writes a
#     name as text, the regclass of pg_catalog.setval('<schema>.<sequence>', ...) and of
#     a column default's nextval('<schema>.<sequence>'::regclass). Every other literal,
#     body, comment and row it leaves as it is. The two names are compared as text, never
#     as numbers. It writes BEGIN first, and COMMIT last only once it has written the
#     target's CREATE SCHEMA in place of the source's, read pg_restore's closing comment
#     between statements, and refused nothing, so a script cut short, refused, or
#     creating no schema of the source's name reaches psql with no COMMIT and is rolled
#     back when psql's connection closes. It refuses, writing no COMMIT and
#     returning 1, a script that names the source schema anywhere it would not rename
#     it -- in a statement, a backslash command, or a literal or body (the quoted name
#     anywhere, or a bare name as a word of its own) -- that holds a transaction
#     statement of its own, or a COPY not alone on its line, or that ends inside a
#     literal, a body or rows: loading it would write into the source schema on the
#     second server, which may be the one that server serves, or psql would read it
#     otherwise than the filter did. It reads the script as bytes (the C locale), so
#     every awk splits it alike.
#
# load_postgresql_schema <dump file> <host> <target schema>
#     Loads the archive into OPUS_DB_DATABASE on the host as the target schema, in one
#     transaction, then has PostgreSQL gather the statistics of the schema's tables, as
#     pg_restore's documentation advises after a load: the import gathered them on the
#     first server, and a dump does not carry them. Returns 1 when the load or the
#     statistics fail; a failed load leaves no schema behind.
#
# Inputs: OPUS_DB_HOST, OPUS_DB_DATABASE, OPUS_DB_USER and OPUS_DB_PASSWORD, from
# _read_deploy_env.sh.

postgresql_password_file() {
    local user=${OPUS_DB_USER//\\/\\\\}
    local password=${OPUS_DB_PASSWORD//\\/\\\\}
    user=${user//:/\\:}
    password=${password//:/\\:}
    if ! PGPASSFILE=$(mktemp --tmpdir opus_pgpass.XXXXXXXX); then
        echo "ERROR: could not create a password file in the temporary directory."
        return 1
    fi
    export PGPASSFILE
    unset PGPASSWORD
    trap 'rm -f -- "${PGPASSFILE}"' EXIT
    # printf is a builtin, so the password is on no process's command line.
    printf '*:*:*:%s:%s\n' "${user}" "${password}" > "${PGPASSFILE}"
}

postgresql_dbname() {
    local name=${OPUS_DB_DATABASE//\\/\\\\}
    name=${name//\'/\\\'}
    printf "dbname='%s'" "${name}"
}

postgresql_schema_name_is_usable() {
    if [[ ! $1 =~ ^[A-Za-z0-9_]{1,63}$ ]]; then
        echo "'$1' cannot name an OPUS schema: a name is 1 to 63 ASCII letters, digits"
        echo "and underscores."
        return 1
    fi
}

postgresql_schema_pattern() {
    printf '"%s"' "${1//\"/\"\"}"
}

dump_postgresql_schema() {
    local schema=$1
    local dump_file=$2
    pg_dump --host="${OPUS_DB_HOST}" --username="${OPUS_DB_USER}" \
        --dbname="$(postgresql_dbname)" --no-password \
        --schema="$(postgresql_schema_pattern "${schema}")" \
        --format=custom --file="${dump_file}"
}

dumped_postgresql_schema() {
    local dump_file=$1
    local listing
    local created
    local name
    local -a entries
    local -a statements
    if ! listing=$(pg_restore --list "${dump_file}"); then
        echo "ERROR: ${dump_file} is not an archive pg_restore can read." >&2
        return 1
    fi
    # A table-of-contents line is "<id>; <class> <oid> SCHEMA - <name> <owner>".
    mapfile -t entries < <(
        sed -n 's/^\([0-9]*\); [0-9]* [0-9]* SCHEMA - .*/\1/p' <<< "${listing}"
    )
    if [[ ${#entries[@]} -ne 1 ]]; then
        echo "ERROR: ${dump_file} holds ${#entries[@]} schemas, not one." >&2
        return 1
    fi
    # The list names the one entry to restore, by its id.
    if ! created=$(pg_restore --use-list=/dev/stdin --file=- "${dump_file}" \
        <<< "${entries[0]};"); then
        echo "ERROR: ${dump_file} is not an archive pg_restore can read." >&2
        return 1
    fi
    mapfile -t statements < <(grep '^CREATE SCHEMA ' <<< "${created}")
    name=${statements[0]-}
    name=${name#CREATE SCHEMA }
    name=${name%;}
    # A bare identifier, or one in double quotes with a double quote in it doubled.
    if [[ ${#statements[@]} -ne 1 \
        || ! ${name} =~ ^(\"([^\"]|\"\")+\"|[a-z_][a-z0-9_$]*)$ ]]; then
        echo "ERROR: ${dump_file} does not say which schema it holds: its schema entry" >&2
        echo "       restores to no CREATE SCHEMA of one line." >&2
        return 1
    fi
    if [[ ${name} == \"* ]]; then
        name=${name:1:-1}
        name=${name//\"\"/\"}
    fi
    echo "${name}"
}

postgresql_schema_exists() {
    local host=$1
    local schema=$2
    local count
    # The name is given to psql as a variable and quoted by psql as a literal.
    if ! count=$(echo "SELECT count(*) FROM pg_namespace WHERE nspname = :'schema';" \
        | psql --host="${host}" --username="${OPUS_DB_USER}" \
            --dbname="$(postgresql_dbname)" --no-password --no-psqlrc \
            --tuples-only --no-align --set=ON_ERROR_STOP=1 --set=schema="${schema}"); then
        echo "ERROR: could not ask ${host} whether ${OPUS_DB_DATABASE} has ${schema}."
        return 2
    fi
    [[ ${count} -ne 0 ]]
}

postgresql_major() {
    local version=${1#*) }
    version=${version%%[!0-9]*}
    [[ -n ${version} ]] && echo "${version}"
}

postgresql_versions_fit() {
    local dump_file=$1
    local host=$2
    local dumped
    local client
    local peer
    local -
    set -o pipefail
    if ! dumped=$(pg_restore --list "${dump_file}" \
        | sed -n 's/^;[[:space:]]*Dumped from database version: //p'); then
        echo "ERROR: ${dump_file} is not an archive pg_restore can read."
        return 2
    fi
    if ! dumped=$(postgresql_major "${dumped}"); then
        echo "ERROR: ${dump_file} does not say which PostgreSQL it was dumped from."
        return 2
    fi
    if ! client=$(postgresql_major "$(pg_restore --version)"); then
        echo "ERROR: pg_restore does not say which PostgreSQL it is of."
        return 2
    fi
    if ! peer=$(echo "SHOW server_version_num;" \
        | psql --host="${host}" --username="${OPUS_DB_USER}" \
            --dbname="$(postgresql_dbname)" --no-password --no-psqlrc \
            --tuples-only --no-align --set=ON_ERROR_STOP=1) \
        || [[ ! ${peer} =~ ^[0-9]+$ ]]; then
        echo "ERROR: could not ask ${host} which PostgreSQL it runs."
        return 2
    fi
    peer=$((peer / 10000))
    if [[ ${peer} -lt ${dumped} ]]; then
        echo "${dump_file} was dumped from PostgreSQL ${dumped}, and ${host} runs"
        echo "PostgreSQL ${peer}. A dump loads into a server of the major version it was"
        echo "dumped from or a later one: the second server runs the first's major version"
        echo "or a later one."
        return 1
    fi
    if [[ ${client} -gt ${peer} ]]; then
        echo "pg_restore is PostgreSQL ${client}'s, and ${host} runs PostgreSQL ${peer}."
        echo "The script pg_restore writes sets parameters of its own major version, which"
        echo "an older server does not have. Put the client programs of PostgreSQL ${peer}"
        echo "first on PATH: they read a dump of PostgreSQL ${dumped} and write what"
        echo "${host} reads."
        return 1
    fi
}

rename_schema_in_restore_script() {
    LC_ALL=C OPUS_SOURCE_SCHEMA=$1 OPUS_TARGET_SCHEMA=$2 awk '
        # Doubles each of a quote character, as a quoted identifier or a literal writes one.
        function doubled(name, quote,    out) {
            out = name
            gsub(quote, quote quote, out)
            return out
        }
        # Whether a character can be part of an identifier, or follow one in it.
        function identifier_character(character) {
            return character ~ /[A-Za-z0-9_$\200-\377]/
        }
        # The last character of some text, or the empty string.
        function last(text) {
            return substr(text, length(text), 1)
        }
        # Replaces every occurrence of a literal string, with no pattern characters.
        function replaced(text, old, new,    out, at) {
            out = ""
            while ((at = index(text, old)) > 0) {
                out = out substr(text, 1, at - 1) new
                text = substr(text, at + length(old))
            }
            return out text
        }
        # Replaces the bare name where it qualifies another, so where it is followed by a
        # dot and not preceded by a character of an identifier or a quote; previous is the
        # character before the text.
        function bare_replaced(text, old, new, previous,    out, at, before) {
            out = ""
            while ((at = index(text, old ".")) > 0) {
                before = at > 1 ? substr(text, at - 1, 1) : (out == "" ? previous : last(out))
                if (before == "\"" || identifier_character(before)) {
                    out = out substr(text, 1, at + length(old))
                } else {
                    out = out substr(text, 1, at - 1) new "."
                }
                text = substr(text, at + length(old) + 1)
            }
            return out text
        }
        # Whether some text names the source schema as an identifier would: quoted (as a
        # literal writes the quoted name, too), or as a word of its own.
        function names(text,    from, at, before, after) {
            if (index(text, quoted_source) > 0 || index(text, literal_quoted_source) > 0) {
                return 1
            }
            from = 1
            while ((at = index(substr(text, from), source)) > 0) {
                at += from - 1
                before = at > 1 ? substr(text, at - 1, 1) : ""
                after = substr(text, at + length(source), 1)
                if (!identifier_character(before) && !identifier_character(after)) {
                    return 1
                }
                from = at + 1
            }
            return 0
        }
        function refuse(why) {
            print "ERROR: " why > "/dev/stderr"
            refused = 1
            exit 1
        }
        # Refuses a line naming the source other than where it qualifies a name, saying
        # what such a schema does load under.
        function unrenamable() {
            refuse("the restore script names " source " where it cannot be renamed: " line \
                "\n       The load renames the schema only where it qualifies a name. A script naming" \
                "\n       " source " anywhere else, as one with an object of its own named " source " does," \
                "\n       loads only under its own name, " source ".")
        }
        # The position of the quote that closes a literal or a quoted identifier whose text
        # goes on from position at of the line, or 0 when it does not close on the line. A
        # doubled quote is one quote of the text, and so, with escapes, is a character
        # after a backslash.
        function closing(at, quote, escapes,    character) {
            while (at <= length(line)) {
                character = substr(line, at, 1)
                if (escapes && character == "\\") {
                    at += 2
                } else if (character != quote) {
                    at++
                } else if (substr(line, at + 1, 1) == quote) {
                    at += 2
                } else {
                    return at
                }
            }
            return 0
        }
        # Names the target in the text of a regclass that names a sequence of the source.
        function regclass_renamed(text) {
            if (index(text, literal_quoted_source ".") == 1) {
                return literal_target substr(text, length(literal_quoted_source) + 1)
            }
            if (bare && index(text, source ".") == 1) {
                return literal_target substr(text, length(source) + 1)
            }
            return text
        }
        # Writes a piece of a statement outside every literal, body and quoted identifier,
        # the bare name renamed where it qualifies another; refuses one that names the
        # source otherwise.
        function flush(    piece) {
            piece = pending
            pending = ""
            if (renaming && piece != "") {
                if (bare) {
                    piece = bare_replaced(piece, source, target, last(written))
                }
                if (names(replaced(piece, target, ""))) {
                    unrenamable()
                }
            }
            written = written piece
        }
        # Writes the text of a literal from position at of the line to its closing quote,
        # or to the end of the line, and returns the position after it. Only the text of
        # the regclass of setval or nextval is renamed; any other text naming the source is
        # refused.
        function literal(at, regclass,    stop, text) {
            stop = closing(at, SQ, state == "escaped literal")
            text = substr(line, at, (stop > 0 ? stop : length(line) + 1) - at)
            if (renaming) {
                if (stop > 0 && (regclass == "setval" && substr(line, stop + 1, 1) == "," \
                    || regclass == "nextval" && substr(line, stop + 1, 10) == "::regclass")) {
                    text = regclass_renamed(text)
                    if (names(replaced(text, literal_target, ""))) {
                        unrenamable()
                    }
                } else if (names(text)) {
                    refuse("the restore script names " source " inside a literal: " line)
                }
            }
            written = written text
            if (stop == 0) {
                return length(line) + 1
            }
            written = written SQ
            state = ""
            return stop + 1
        }
        # Writes a quoted identifier from position at of the line (its opening quote when
        # opening is 1) to its closing quote, or to the end of the line, and returns the
        # position after it. The source quoted is renamed where it qualifies a name and
        # refused anywhere else.
        function identifier(at, opening,    stop, text) {
            stop = closing(at + opening, DQ, 0)
            text = substr(line, at, (stop > 0 ? stop + 1 : length(line) + 1) - at)
            if (renaming && opening && text == quoted_source) {
                if (substr(line, stop + 1, 1) != ".") {
                    unrenamable()
                }
                text = target
            }
            written = written text
            if (stop == 0) {
                return length(line) + 1
            }
            state = ""
            return stop + 1
        }
        # Writes a dollar-quoted body from position at of the line to its closing
        # delimiter, or to the end of the line, and returns the position after it. A body
        # naming the source is refused.
        function body(at,    text, stop) {
            text = substr(line, at)
            stop = index(text, delimiter)
            if (stop > 0) {
                text = substr(text, 1, stop - 1)
            }
            if (renaming && names(text)) {
                refuse("the restore script names " source " inside a dollar-quoted body: " line)
            }
            written = written text
            if (stop == 0) {
                return length(line) + 1
            }
            written = written delimiter
            state = ""
            return at + stop - 1 + length(delimiter)
        }
        # Checks the statement that starts at position at of the line: one of its own that
        # begins or ends a transaction is refused, and a COPY is let through only alone on
        # its line and ending FROM stdin;, whose rows then follow.
        function starts(at,    words) {
            at_start = 0
            words = toupper(substr(line, at))
            if (words ~ /^(BEGIN|COMMIT|ROLLBACK|ABORT|END|START[ \t]+TRANSACTION)([ \t;]|$)/) {
                refuse("the restore script holds a transaction statement of its own: " line)
            }
            if (words ~ /^COPY[ \t(]/) {
                if (substr(line, 1, at - 1) !~ /^[ \t]*$/ || line !~ / FROM stdin;$/) {
                    refuse("the restore script holds a COPY not alone on its line: " line)
                }
                copying = 1
            }
        }
        # The line as psql is to read it: the schema renamed where the line names it as
        # one, everything else as it is.
        function filtered(    at, character, escaped, regclass) {
            written = ""
            pending = ""
            copying = 0
            at = 1
            if (state == "literal" || state == "escaped literal") {
                at = literal(1, "")
            } else if (state == "identifier") {
                at = identifier(1, 0)
            } else if (state == "body") {
                at = body(1)
            }
            while (at <= length(line)) {
                character = substr(line, at, 1)
                if (substr(line, at, 2) == "--") {
                    # A comment, to the end of the line.
                    flush()
                    written = written substr(line, at)
                    break
                }
                if (character == "\\") {
                    # A backslash command of psql, to the end of the line.
                    flush()
                    if (renaming && names(substr(line, at))) {
                        unrenamable()
                    }
                    written = written substr(line, at)
                    break
                }
                if (at_start && character != " " && character != "\t") {
                    starts(at)
                }
                if (character == SQ) {
                    escaped = pending ~ /(^|[^A-Za-z0-9_$\200-\377])[Ee]$/
                    flush()
                    regclass = ""
                    if (written ~ /(^|[^A-Za-z0-9_$.\200-\377])(pg_catalog\.)?setval\($/) {
                        regclass = "setval"
                    } else if (written ~ /(^|[^A-Za-z0-9_$.\200-\377])nextval\($/) {
                        regclass = "nextval"
                    }
                    written = written SQ
                    state = escaped ? "escaped literal" : "literal"
                    at = literal(at + 1, regclass)
                } else if (character == DQ) {
                    flush()
                    state = "identifier"
                    at = identifier(at, 1)
                } else if (character == "$" && !identifier_character(last(written pending)) \
                    && match(substr(line, at), /^\$([A-Za-z_\200-\377][A-Za-z0-9_\200-\377]*)?\$/)) {
                    flush()
                    delimiter = substr(line, at, RLENGTH)
                    written = written delimiter
                    state = "body"
                    at = body(at + RLENGTH)
                } else {
                    if (character == ";") {
                        if (copying && at != length(line)) {
                            refuse("the restore script holds a COPY not alone on its line: " line)
                        }
                        at_start = 1
                    }
                    pending = pending character
                    at++
                }
            }
            flush()
            return written
        }
        BEGIN {
            SQ = "\047"
            DQ = "\""
            source = ENVIRON["OPUS_SOURCE_SCHEMA"]
            target = DQ doubled(ENVIRON["OPUS_TARGET_SCHEMA"], DQ) DQ
            quoted_source = DQ doubled(source, DQ) DQ
            literal_target = doubled(target, SQ)
            literal_quoted_source = doubled(quoted_source, SQ)
            bare = source ~ /^[a-z_][a-z0-9_$]*$/
            # Each concatenated with the empty string, so compared as text: awk compares
            # two values from the environment that look like numbers as numbers.
            renaming = (source "") != (ENVIRON["OPUS_TARGET_SCHEMA"] "")
            at_start = 1
            print "BEGIN;"
        }
        in_rows {
            print
            if ($0 == "\\.") {
                in_rows = 0
            }
            next
        }
        {
            line = $0
            if (state == "" && at_start && line == "-- PostgreSQL database dump complete") {
                complete = 1
            }
            if (state == "" && at_start && (line == "CREATE SCHEMA " quoted_source ";" \
                || bare && line == "CREATE SCHEMA " source ";")) {
                print "CREATE SCHEMA " target ";"
                created = 1
                next
            }
            line = filtered()
            if (copying && (state != "" || !at_start)) {
                refuse("the restore script holds a COPY not alone on its line: " $0)
            }
            print line
            in_rows = copying
        }
        END {
            if (refused) {
                exit 1
            }
            if (!complete || in_rows || state != "") {
                print "ERROR: the restore script ended before pg_restore finished it." > "/dev/stderr"
                exit 1
            }
            if (!created) {
                print "ERROR: the restore script creates no schema " source "." > "/dev/stderr"
                exit 1
            }
            print "COMMIT;"
        }
    '
}

load_postgresql_schema() {
    local dump_file=$1
    local host=$2
    local target=$3
    local source
    # A load that fails part way must fail the pipeline, not end with psql's status
    # alone: psql given a script with no COMMIT exits 0, having committed nothing.
    local -
    set -o pipefail
    if ! source=$(dumped_postgresql_schema "${dump_file}"); then
        return 1
    fi
    # --no-owner and --no-privileges: the schema and everything in it belong to the
    # account that loads it, which is the account OPUS serves as on that server, and the
    # first server's grants name accounts the second may not have.
    if ! pg_restore --file=- --no-owner --no-privileges --no-tablespaces "${dump_file}" \
        | rename_schema_in_restore_script "${source}" "${target}" \
        | psql --host="${host}" --username="${OPUS_DB_USER}" \
            --dbname="$(postgresql_dbname)" --no-password --no-psqlrc --quiet \
            --set=ON_ERROR_STOP=1 --output=/dev/null; then
        echo "ERROR: the load of ${target} failed, and was rolled back."
        return 1
    fi
    # ANALYZE each table in turn, named by psql from the catalog; \gexec runs each row.
    # With no statement timeout, as pg_dump and pg_restore's script give themselves, so
    # that one set on the account for the web application does not stop a large table's.
    if ! echo "SET statement_timeout = 0;
               SELECT format('ANALYZE %I.%I', schemaname, tablename) FROM pg_tables
               WHERE schemaname = :'schema' ORDER BY tablename \\gexec" \
        | psql --host="${host}" --username="${OPUS_DB_USER}" \
            --dbname="$(postgresql_dbname)" --no-password --no-psqlrc --quiet \
            --set=ON_ERROR_STOP=1 --set=schema="${target}" --output=/dev/null; then
        echo "ERROR: ${target} is loaded, and PostgreSQL could not gather its statistics."
        echo "       Gather them before it is served: ANALYZE each of its tables."
        return 1
    fi
}
