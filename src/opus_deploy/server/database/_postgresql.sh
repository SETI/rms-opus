# This file should only be used with "source"
#
# The dump and the load of one OPUS schema on PostgreSQL, which dump_db.sh and load_db.sh
# run in place of mysqldump and mysql when deploy.env's OPUS_DB_BRAND is PostgreSQL.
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
# found on PATH, of the servers' major version or later.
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
#     Prints the name of the one schema the archive holds, read from its table of
#     contents. Returns 1, saying so on standard error, when the archive cannot be read or
#     does not hold exactly one schema.
#
# postgresql_schema_exists <host> <schema>
#     Returns 0 when OPUS_DB_DATABASE on the host has the schema, 1 when it does not, and
#     2, saying so, when the server cannot be asked.
#
# rename_schema_in_restore_script <source schema> <target schema>
#     A filter from pg_restore's script of a one-schema archive to psql. It names the
#     target schema wherever the script names the source schema as one -- CREATE SCHEMA,
#     and every name it qualifies, as a bare or a quoted identifier, in statements and in
#     the text of a regclass such as setval's -- and leaves the rows of every COPY, and
#     comments, as they are. It writes BEGIN first, and COMMIT last only once it has read
#     pg_restore's closing line and refused nothing, so a script cut short, or refused,
#     reaches psql with no COMMIT and is rolled back when psql's connection closes. It
#     refuses, writing no COMMIT and returning 1, a script that names the source schema
#     anywhere it would not rename it, or that holds a transaction statement of its own:
#     loading it would write into the source schema on the second server, which may be
#     the one that server serves.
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

postgresql_schema_pattern() {
    printf '"%s"' "${1//\"/\"\"}"
}

dump_postgresql_schema() {
    local schema=$1
    local dump_file=$2
    pg_dump --host="${OPUS_DB_HOST}" --username="${OPUS_DB_USER}" \
        --dbname="${OPUS_DB_DATABASE}" --no-password \
        --schema="$(postgresql_schema_pattern "${schema}")" \
        --format=custom --file="${dump_file}"
}

dumped_postgresql_schema() {
    local dump_file=$1
    local listing
    local -a schemas
    if ! listing=$(pg_restore --list "${dump_file}"); then
        echo "ERROR: ${dump_file} is not an archive pg_restore can read." >&2
        return 1
    fi
    # A table-of-contents line is "<id>; <class> <oid> SCHEMA - <name> <owner>".
    mapfile -t schemas < <(
        sed -n 's/^[0-9]*; [0-9]* [0-9]* SCHEMA - \(.*\) [^ ]*$/\1/p' <<< "${listing}"
    )
    if [[ ${#schemas[@]} -ne 1 ]]; then
        echo "ERROR: ${dump_file} holds ${#schemas[@]} schemas, not one." >&2
        return 1
    fi
    echo "${schemas[0]}"
}

postgresql_schema_exists() {
    local host=$1
    local schema=$2
    local count
    # The name is given to psql as a variable and quoted by psql as a literal.
    if ! count=$(echo "SELECT count(*) FROM pg_namespace WHERE nspname = :'schema';" \
        | psql --host="${host}" --username="${OPUS_DB_USER}" \
            --dbname="${OPUS_DB_DATABASE}" --no-password --no-psqlrc \
            --tuples-only --no-align --set=ON_ERROR_STOP=1 --set=schema="${schema}"); then
        echo "ERROR: could not ask ${host} whether ${OPUS_DB_DATABASE} has ${schema}."
        return 2
    fi
    [[ ${count} -ne 0 ]]
}

rename_schema_in_restore_script() {
    OPUS_SOURCE_SCHEMA=$1 OPUS_TARGET_SCHEMA=$2 awk '
        # Doubles each double quote, as a quoted identifier writes one.
        function doubled(name,    out) {
            out = name
            gsub(/"/, "\"\"", out)
            return out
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
        # dot and not preceded by a character of an identifier or a quote.
        function bare_replaced(text, old, new,    out, at, before) {
            out = ""
            while ((at = index(text, old ".")) > 0) {
                before = at > 1 ? substr(text, at - 1, 1) : substr(out, length(out), 1)
                if (before ~ /[A-Za-z0-9_$"]/) {
                    out = out substr(text, 1, at + length(old))
                } else {
                    out = out substr(text, 1, at - 1) new "."
                }
                text = substr(text, at + length(old) + 1)
            }
            return out text
        }
        # Whether the line still holds the name as an identifier of its own.
        function names(text, old, quoted,    at, before, after) {
            if (index(text, quoted) > 0) {
                return 1
            }
            while ((at = index(text, old)) > 0) {
                before = at > 1 ? substr(text, at - 1, 1) : ""
                after = substr(text, at + length(old), 1)
                if (before !~ /[A-Za-z0-9_$]/ && after !~ /[A-Za-z0-9_$]/) {
                    return 1
                }
                text = substr(text, at + length(old))
            }
            return 0
        }
        function refuse(why) {
            print "ERROR: " why > "/dev/stderr"
            refused = 1
            exit 1
        }
        BEGIN {
            source = ENVIRON["OPUS_SOURCE_SCHEMA"]
            target = "\"" doubled(ENVIRON["OPUS_TARGET_SCHEMA"]) "\""
            quoted_source = "\"" doubled(source) "\""
            bare = source ~ /^[a-z_][a-z0-9_$]*$/
            renaming = source != ENVIRON["OPUS_TARGET_SCHEMA"]
            print "BEGIN;"
        }
        in_rows {
            print
            if ($0 == "\\.") {
                in_rows = 0
            }
            next
        }
        /^--/ {
            if ($0 == "-- PostgreSQL database dump complete") {
                complete = 1
            }
            print
            next
        }
        /^(BEGIN|COMMIT|ROLLBACK|START TRANSACTION|END)( |;|$)/ {
            refuse("the restore script holds a transaction statement of its own: " $0)
        }
        renaming {
            line = replaced($0, "CREATE SCHEMA " quoted_source ";", "CREATE SCHEMA " target ";")
            line = replaced(line, quoted_source ".", target ".")
            if (bare) {
                if (line == "CREATE SCHEMA " source ";") {
                    line = "CREATE SCHEMA " target ";"
                }
                line = bare_replaced(line, source, target)
            }
            if (names(replaced(line, target, ""), source, quoted_source)) {
                refuse("the restore script names " source " where it cannot be renamed: " $0)
            }
        }
        !renaming {
            line = $0
        }
        {
            print line
            if (line ~ /^COPY .* FROM stdin;$/) {
                in_rows = 1
            }
        }
        END {
            if (refused) {
                exit 1
            }
            if (!complete) {
                print "ERROR: the restore script ended before pg_restore finished it." > "/dev/stderr"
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
        | psql --host="${host}" --username="${OPUS_DB_USER}" --dbname="${OPUS_DB_DATABASE}" \
            --no-password --no-psqlrc --quiet --set=ON_ERROR_STOP=1 --output=/dev/null; then
        echo "ERROR: the load of ${target} failed, and was rolled back."
        return 1
    fi
    # ANALYZE each table in turn, named by psql from the catalog; \gexec runs each row.
    # With no statement timeout, as pg_dump and pg_restore's script give themselves, so
    # that one set on the account for the web application does not stop a large table's.
    if ! echo "SET statement_timeout = 0;
               SELECT format('ANALYZE %I.%I', schemaname, tablename) FROM pg_tables
               WHERE schemaname = :'schema' ORDER BY tablename \\gexec" \
        | psql --host="${host}" --username="${OPUS_DB_USER}" --dbname="${OPUS_DB_DATABASE}" \
            --no-password --no-psqlrc --quiet --set=ON_ERROR_STOP=1 \
            --set=schema="${target}" --output=/dev/null; then
        echo "ERROR: ${target} is loaded, and PostgreSQL could not gather its statistics."
        echo "       Gather them before it is served: ANALYZE each of its tables."
        return 1
    fi
}
