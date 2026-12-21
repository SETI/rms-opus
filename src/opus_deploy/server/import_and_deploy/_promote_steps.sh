# This file should only be used with "source"
#
# The steps of a promotion that can fail on their own, as functions, so that a test can
# run each one without running _promote.sh.
#
# Defines these functions and runs nothing, so a test can source it.
#
# service_action <action> <unit>
#     Runs "sudo systemctl <action> <unit>" and returns its status. When it fails --
#     sudo refused, as after a mistyped password, or the unit did not <action> -- it
#     prints an error naming the command and the status, which the caller's own message
#     follows. A caller runs it in an if or with ||, so that under set -e the script does
#     not end at a failed sudo without saying what is running and what is not.
#
# start_web_service_again
#     Starts the web service (service_action) after a step that changed nothing has
#     failed while it was stopped. When it does not start, says the site is down and how
#     to start it. Returns 0 either way, since the caller is already failing.
#
# previous_db_name <deployed opus.toml> <target schema>
#     Prints the schema the served installation's opus.toml names, when that file
#     exists, names a schema, and the schema is not the target. Prints nothing
#     otherwise: on a first deploy, and on a redeploy of the schema being served.
#
# check_served_database <deployed opus.toml>
#     Compares the brand the file names (a file naming none reads MySQL) with deploy.env's
#     OPUS_DB_BRAND and, on PostgreSQL, the database it names with OPUS_DB_DATABASE; the
#     host is not compared. Returns 0 when the file is absent, as on a first deploy into
#     an installation root, or when both are the same. Otherwise prints what each names,
#     and that an installation of another brand or database is deployed into an
#     installation root of its own, and returns 1: the sessions and carts are carried
#     over within one brand and one database, so a deploy or an update does not take the
#     served schema's name to another brand or another PostgreSQL database. The file is
#     read by previous_db_name's rule, and the database deploy.env names is compared
#     with it escaped by toml_escape, as the file was written.
#
# toml_escape <text>
#     Prints the text as _write_opus_toml.sh writes a value into a TOML basic string: a
#     backslash and a double quote each after a backslash. Its rule is the generator's.
#
# carry_over_sessions <served schema>
#     Replaces the target schema's sessions and carts with the served schema's unexpired
#     sessions that own a cart, and their carts (opus_import
#     --carry-over-sessions-from). It runs while the
#     web service is stopped, before the switch. When it fails it starts the web service
#     again, on the installation that was serving, and returns 1; nothing has switched.
#     When that start fails too, it says the site is down and how to start it.
#     It does the same when opus_import --help fails, since that does not show whether
#     the option exists. When the help succeeds and lists no such option, as an older
#     release's does, it warns and returns 0, and the promotion goes on without the
#     carry-over.
#
# warm_search
#     Skipped when OPUS_WARM_SEARCH is exactly "false"; any other value, or none, warms.
#     Asks the site for the landing page and the common searches once (opus_manage
#     warm_search), so the first visitors find them ready. A failure is a warning, never
#     a failed deploy: the site serves, only more slowly at first. Returns 0.
#
# Inputs: OPUS_CONFIG (exported by _opus_setup_environment.sh) naming the staged
# installation's configuration, and that installation's virtualenv active, so that
# opus_import and opus_manage are its own; OPUS_WEB_SERVICE (from _read_deploy_env.sh).
# OPUS_SERVICE_COMMAND, when set, replaces "sudo systemctl" as the command that starts,
# stops or restarts a service.

service_action() {
    local action=$1
    local unit=$2
    local status=0
    ${OPUS_SERVICE_COMMAND:-sudo systemctl} "${action}" "${unit}" || status=$?
    if [[ ${status} -ne 0 ]]; then
        echo "ERROR: sudo systemctl ${action} ${unit} failed with status ${status}:"
        echo "       sudo refused, as after a mistyped password, or ${unit} did not ${action}."
    fi
    return "${status}"
}

start_web_service_again() {
    if ! service_action start "${OPUS_WEB_SERVICE}"; then
        echo "       The site is down. Start it with: sudo systemctl start ${OPUS_WEB_SERVICE}"
    fi
}

previous_db_name() {
    local deployed_toml=$1
    local target=$2
    local served
    if [[ ! -f ${deployed_toml} ]]; then
        return 0
    fi
    # The rule deploy_new_code_only.sh reads the served schema by.
    served=$(sed -n 's/^schema *= *"\(.*\)"/\1/p' "${deployed_toml}")
    if [[ -n ${served} && ${served} != "${target}" ]]; then
        echo "${served}"
    fi
    return 0
}

toml_escape() {
    printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g'
}

check_served_database() {
    local deployed_toml=$1
    local line
    local served_brand=MySQL
    local served_database=""
    if [[ ! -f ${deployed_toml} ]]; then
        return 0
    fi
    while IFS= read -r line || [[ -n ${line} ]]; do
        if [[ ${line} =~ ^brand\ *=\ *\"(.*)\" ]]; then
            served_brand=${BASH_REMATCH[1]}
        elif [[ ${line} =~ ^database\ *=\ *\"(.*)\" ]]; then
            served_database=${BASH_REMATCH[1]}
        fi
    done < "${deployed_toml}"
    # The file holds the database as the generator escaped it, so deploy.env's is
    # compared escaped the same way.
    if [[ ${served_brand} == "${OPUS_DB_BRAND}" ]]; then
        if [[ ${OPUS_DB_BRAND} != PostgreSQL \
            || ${served_database} == "$(toml_escape "${OPUS_DB_DATABASE}")" ]]; then
            return 0
        fi
    fi
    echo "ERROR: the installation being served reads ${served_brand}${served_database:+, database ${served_database}},"
    echo "       and deploy.env names ${OPUS_DB_BRAND}${OPUS_DB_DATABASE:+, database ${OPUS_DB_DATABASE}}."
    echo "       An installation of another brand or database is deployed into an"
    echo "       installation root of its own: a copy of the deploy scripts whose deploy.env"
    echo "       names another OPUS_DIR. Sessions and carts are not carried between brands"
    echo "       or databases."
    return 1
}

carry_over_sessions() {
    local served=$1
    local help
    # A help that cannot be read says nothing about the option, so it fails the promotion.
    if ! help=$(opus_import --help); then
        echo "ERROR: opus_import --help failed, so whether the release being promoted"
        echo "       can carry sessions over is unknown."
        echo "       Nothing has been switched; restarting what was running before."
        start_web_service_again
        return 1
    fi
    # Going back to a release older than the option promotes it without the carry-over.
    if [[ ${help} != *--carry-over-sessions-from* ]]; then
        echo "WARNING: the release being promoted cannot carry sessions over; the"
        echo "         sessions and carts in ${served} stay there."
        return 0
    fi
    if ! opus_import --carry-over-sessions-from "${served}"; then
        echo "ERROR: could not carry sessions and carts over from ${served}."
        echo "       Nothing has been switched; restarting what was running before."
        start_web_service_again
        return 1
    fi
    return 0
}

warm_search() {
    if [[ ${OPUS_WARM_SEARCH:-true} == false ]]; then
        echo "Skipping the warm-up: OPUS_WARM_SEARCH is false."
        return 0
    fi
    if ! opus_manage warm_search; then
        echo "WARNING: opus_manage warm_search failed; the site is serving, and the"
        echo "         first visitors' searches fill the cache instead."
    fi
    return 0
}
