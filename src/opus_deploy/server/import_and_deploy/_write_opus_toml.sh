#!/bin/bash
#
# Write a server installation's opus.toml from the deploy environment.
#
# Usage:
#     _write_opus_toml.sh <output_path>
#
# This is a separate program rather than a block inside _opus_setup_environment.sh
# so that it can be run on its own against a controlled environment and the file it
# produces loaded through opus_config.load_config -- which is what
# tests/opus_packaging/test_deploy_config_generator.py does. A generator whose only
# exercise is a production deploy is a generator nobody has checked.
#
# Every variable below must be exported by the caller. The deploy chain reads them
# from secrets/deploy.env beside these scripts (see deploy.env.template) plus the
# values _opus_setup_environment.sh derives per installation.

set -euo pipefail

if [[ $# -ne 1 ]]; then
    echo "Usage: $(basename "$0") <output_path>" >&2
    exit 2
fi
OUTPUT_PATH=$1

# Every value below is interpolated into a TOML basic string, where a backslash
# escapes and a double quote ends the string. Escaping those two is not enough on its
# own: TOML also forbids a literal control character anywhere in a basic string, and
# no escape written here can smuggle one in. A newline or a tab in a password or a
# path is a configuration error rather than something to encode, so it is refused
# before anything is written, naming the variable at fault -- the alternative is a
# file that this installation's own loader rejects at startup.
#
# The same loop catches an unset or empty variable, so a deploy environment missing a
# key stops here rather than writing a file with an empty database password or an
# empty Django secret key. `set -u` alone is not enough: it reports
# `!_toml_var: unbound variable`, naming this loop's own variable rather than the one
# the operator has to fix, so the check is explicit and the message names the culprit.
for _toml_var in \
    OPUS_DB_NAME OPUS_DB_HOST OPUS_DB_USER OPUS_DB_PASSWORD PDS3_HOLDINGS_DIR \
    PDS4_HOLDINGS_DIR OPUS_LOG_DIR OPUS_DIR LAST_BLOG_UPDATE_FILE NOTIFICATION_FILE \
    OPUS_SECRET_KEY OPUS_ALLOWED_HOSTS OPUS_CACHE_PREFIX OPUS_PUBLIC_URL \
    OPUS_PRODUCT_HTTP_PATH OPUS_VIEWMASTER_URL OPUS_TAR_FILE_URL; do
    if [[ ! -v $_toml_var ]]; then
        echo "ERROR: $_toml_var is not set in the deploy environment." >&2
        exit 1
    fi
    if [[ -z ${!_toml_var} ]]; then
        echo "ERROR: $_toml_var is empty in the deploy environment." >&2
        exit 1
    fi
    # deploy.env.template ships every value as a quoted <PLACEHOLDER>. The reader
    # catches an unfilled copy too, but this program is deliberately runnable on its
    # own, so it cannot rely on having been called through the reader: without this
    # check a direct invocation writes `password = "<OPUS_DB_PASSWORD>"` into a file
    # that then loads perfectly well.
    if [[ ${!_toml_var} == \<*\> ]]; then
        echo "ERROR: $_toml_var is still the <PLACEHOLDER> from deploy.env.template." >&2
        exit 1
    fi
    case "${!_toml_var}" in
        *[[:cntrl:]]*)
            echo "ERROR: $_toml_var contains a control character (newline, tab or" >&2
            echo "       similar). TOML forbids one inside a quoted value, so" >&2
            echo "       opus.toml cannot be written. Correct the value and re-run." >&2
            exit 1
            ;;
    esac
done
unset _toml_var

# OPUS_DEBUG is a TOML boolean rather than a string, so it is checked by value
# instead of being escaped. Anything else would produce a file the loader rejects.
case "${OPUS_DEBUG}" in
    true|false) ;;
    *)
        echo "ERROR: OPUS_DEBUG must be exactly 'true' or 'false' (got '${OPUS_DEBUG}')." >&2
        exit 1
        ;;
esac

# OPUS_DB_BRAND is one of the two names the loader knows, so it is checked by value
# rather than escaped; unset or empty is MySQL, as it is to the deploy.env reader.
# OPUS_DB_DATABASE is the database a PostgreSQL connection opens, which the PostgreSQL
# brand requires and MySQL ignores; empty or unset writes "".
OPUS_DB_BRAND=${OPUS_DB_BRAND:-MySQL}
case "${OPUS_DB_BRAND}" in
    MySQL|PostgreSQL) ;;
    *)
        echo "ERROR: OPUS_DB_BRAND must be exactly 'MySQL' or 'PostgreSQL' (got '${OPUS_DB_BRAND}')." >&2
        exit 1
        ;;
esac
OPUS_DB_DATABASE=${OPUS_DB_DATABASE:-}
case "${OPUS_DB_DATABASE}" in
    *[[:cntrl:]]*)
        echo "ERROR: OPUS_DB_DATABASE contains a control character (newline, tab or" >&2
        echo "       similar). TOML forbids one inside a quoted value, so" >&2
        echo "       opus.toml cannot be written. Correct the value and re-run." >&2
        exit 1
        ;;
esac
if [[ ${OPUS_DB_BRAND} == PostgreSQL && -z ${OPUS_DB_DATABASE} ]]; then
    echo "ERROR: OPUS_DB_DATABASE is empty, and the PostgreSQL brand needs the database" >&2
    echo "       its connection opens." >&2
    exit 1
fi

toml_escape() {
    printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g'
}

# On a deployed server collectstatic gathers the static files into
# ${OPUS_DIR}/static_media, which is unrelated to the source directory inside the
# installed distribution, and both static_root and opus_static_root point there.
# Removed first, deliberately: `cat >` truncates an existing file but does NOT change
# its mode, so writing over a leftover temporary file would keep whatever permissions
# that file had and the `umask 077` below would protect nothing -- the password and the
# secret key would sit in a world-readable file until the `chmod 600` at the end.
# OPUS_ALLOWED_HOSTS is a space-separated list in deploy.env and a TOML array here.
# The expansion is deliberately unquoted: splitting on whitespace is what turns the
# one into the other, and each name is escaped and quoted individually afterwards.
toml_host_list() {
    local host separator="" list=""
    for host in ${OPUS_ALLOWED_HOSTS}; do
        list+="${separator}\"$(toml_escape "${host}")\""
        separator=", "
    done
    printf '%s' "${list}"
}

# OPUS_CACHE_LOCATION is optional: empty or unset leaves cache_location out of the
# file, and the application takes its default. A value goes through the same
# control-character check as the required ones.
OPUS_CACHE_LOCATION=${OPUS_CACHE_LOCATION:-}
case "${OPUS_CACHE_LOCATION}" in
    *[[:cntrl:]]*)
        echo "ERROR: OPUS_CACHE_LOCATION contains a control character (newline, tab or" >&2
        echo "       similar). TOML forbids one inside a quoted value, so" >&2
        echo "       opus.toml cannot be written. Correct the value and re-run." >&2
        exit 1
        ;;
esac
database_value=""
if [[ -n ${OPUS_DB_DATABASE} ]]; then
    database_value=$(toml_escape "${OPUS_DB_DATABASE}")
fi

cache_location_line=""
if [[ -n ${OPUS_CACHE_LOCATION} ]]; then
    cache_location_line="cache_location = \"$(toml_escape "${OPUS_CACHE_LOCATION}")\""
fi

# The import's parallelism, each optional: empty or unset leaves the key out, and the
# import takes its default. They are TOML numbers, or for workers the string "max", so
# each is checked by its form here and by its range when the file is loaded. TOML
# forbids a leading zero on a number, so "024" and "00.8" are refused here rather than
# written into a file that would not load.
_toml_whole='^(0|[1-9][0-9]*)$'
_toml_decimal='^(0|[1-9][0-9]*)(\.[0-9]+)?$'
OPUS_IMPORT_WORKERS=${OPUS_IMPORT_WORKERS:-}
OPUS_IMPORT_IMPORTERS=${OPUS_IMPORT_IMPORTERS:-}
OPUS_IMPORT_CPU_FRACTION=${OPUS_IMPORT_CPU_FRACTION:-}
import_lines=""
if [[ -n ${OPUS_IMPORT_WORKERS} ]]; then
    if [[ ${OPUS_IMPORT_WORKERS} == max ]]; then
        import_lines+=$'\nworkers = "max"'
    elif [[ ${OPUS_IMPORT_WORKERS} =~ ${_toml_whole} ]]; then
        import_lines+=$'\n'"workers = ${OPUS_IMPORT_WORKERS}"
    else
        echo "ERROR: OPUS_IMPORT_WORKERS must be a whole number or 'max' (got '${OPUS_IMPORT_WORKERS}')." >&2
        exit 1
    fi
fi
if [[ -n ${OPUS_IMPORT_IMPORTERS} ]]; then
    if [[ ! ${OPUS_IMPORT_IMPORTERS} =~ ${_toml_whole} ]]; then
        echo "ERROR: OPUS_IMPORT_IMPORTERS must be a whole number (got '${OPUS_IMPORT_IMPORTERS}')." >&2
        exit 1
    fi
    import_lines+=$'\n'"importers = ${OPUS_IMPORT_IMPORTERS}"
fi
if [[ -n ${OPUS_IMPORT_CPU_FRACTION} ]]; then
    if [[ ! ${OPUS_IMPORT_CPU_FRACTION} =~ ${_toml_decimal} ]]; then
        echo "ERROR: OPUS_IMPORT_CPU_FRACTION must be a number such as 0.8 (got '${OPUS_IMPORT_CPU_FRACTION}')." >&2
        exit 1
    fi
    import_lines+=$'\n'"cpu_fraction = ${OPUS_IMPORT_CPU_FRACTION}"
fi

rm -f "${OUTPUT_PATH}.tmp"

( umask 077; cat > "${OUTPUT_PATH}.tmp" <<EOF
[database]
brand = "${OPUS_DB_BRAND}"
host = "$(toml_escape "${OPUS_DB_HOST}")"
database = "${database_value}"
schema = "$(toml_escape "${OPUS_DB_NAME}")"
user = "$(toml_escape "${OPUS_DB_USER}")"
password = "$(toml_escape "${OPUS_DB_PASSWORD}")"

[paths]
pds3_holdings = "$(toml_escape "${PDS3_HOLDINGS_DIR}")"
pds4_holdings = "$(toml_escape "${PDS4_HOLDINGS_DIR}")"
opus_log_file = "$(toml_escape "${OPUS_LOG_DIR}")/opus_log.txt"
import_log_dir = "$(toml_escape "${OPUS_LOG_DIR}")"
tar_dir = "$(toml_escape "${OPUS_DIR}")/downloads/"
manifest_dir = "$(toml_escape "${OPUS_DIR}")/manifests/"
last_blog_update_file = "$(toml_escape "${LAST_BLOG_UPDATE_FILE}")"
notification_file = "$(toml_escape "${NOTIFICATION_FILE}")"
static_root = "$(toml_escape "${OPUS_DIR}")/static_media"
opus_static_root = "$(toml_escape "${OPUS_DIR}")/static_media"

[django]
secret_key = "$(toml_escape "${OPUS_SECRET_KEY}")"
debug = ${OPUS_DEBUG}
allowed_hosts = [$(toml_host_list)]
cache_server_prefix = "$(toml_escape "${OPUS_CACHE_PREFIX}")"
${cache_location_line}
public_url = "$(toml_escape "${OPUS_PUBLIC_URL}")"
product_http_path = "$(toml_escape "${OPUS_PRODUCT_HTTP_PATH}")"
viewmaster_url = "$(toml_escape "${OPUS_VIEWMASTER_URL}")"
tar_file_url = "$(toml_escape "${OPUS_TAR_FILE_URL}")"
log_file_level = "INFO"
log_console_level = "INFO"
log_django_level = "WARNING"
log_api_calls = false
fake_error404_probability = 0.0
fake_error500_probability = 0.0

[import]
log_file = "$(toml_escape "${OPUS_LOG_DIR}")/opus_import.log"
debug_log_file = "$(toml_escape "${OPUS_LOG_DIR}")/opus_import_debug.log"${import_lines}
EOF
)
# The rename is atomic within the filesystem, so the destination is never present
# with the caller's umask while it already holds the database password and the
# Django secret key.
mv "${OUTPUT_PATH}.tmp" "${OUTPUT_PATH}"
chmod 600 "${OUTPUT_PATH}"
