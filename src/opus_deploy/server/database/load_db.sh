#!/bin/bash
#
# Load a dumped database onto the second server.
#
# Usage: load_db.sh <dumped database name> [<target database name>]
#
# It reads the dump dump_db.sh wrote of the first database and creates the second on the
# peer from it; without a second name, the database keeps the dump's name. Where it reads
# and which server it loads onto come from deploy.env: OPUS_DB_DUMP_DIR and
# OPUS_PEER_DB_HOST. Nothing here knows the name of any machine, and with no peer
# configured there is nothing for this to do, which it says.
#
# It is the other half of dump_db.sh. Both run scripts, run_full_opus_import.sh and
# run_incremental_opus_update.sh, call the pair through copy_database_to_peer
# (import_and_deploy/_copy_database_to_peer.sh) at their end. A full import loads its new
# database under its own name; an incremental update loads the served database under a
# new one, since the peer's own served database cannot be loaded over.
#
# The brand is deploy.env's OPUS_DB_BRAND. On MySQL it reads dump_db.sh's SQL,
# <dumped database name>.sql, creates the target database on the peer, which fails when
# the peer already has one of that name, and loads the dump into it without the view's
# DEFINER clause. On PostgreSQL it reads dump_db.sh's archive,
# <dumped database name>.dump, and creates the target as a schema of the database
# OPUS_DB_DATABASE names on the peer, which has to exist there
# (database/_postgresql.sh). It refuses a target the import cannot open
# (postgresql_schema_name_is_usable) and a target the peer already has, saying how to
# replace one, and, before loading anything, a peer whose PostgreSQL major version is
# earlier than the one the dump was taken from or than pg_restore's.
set -e

if [[ $# -lt 1 || $# -gt 2 ]]; then
    echo "Usage: $(basename "$0") <dumped_database_name> [<target_database_name>]" >&2
    exit 2
fi

SCRIPT_DIR=$( cd -- "$( dirname -- "${BASH_SOURCE[0]}" )" &> /dev/null && pwd )
SCRIPT_ROOT=$(dirname "${SCRIPT_DIR}")
export SECRETS_DIR="${SCRIPT_ROOT}/secrets"
source "${SCRIPT_ROOT}/import_and_deploy/_read_deploy_env.sh"

if [[ -z ${OPUS_PEER_DB_HOST} ]]; then
    echo "OPUS_PEER_DB_HOST is empty in ${SECRETS_DIR}/deploy.env: there is no second"
    echo "server to load onto."
    exit 1
fi

DUMPED=$1
DATABASE=${2:-$1}

if [[ ${OPUS_DB_BRAND} == PostgreSQL ]]; then
    source "${SCRIPT_DIR}/_postgresql.sh"
    DUMP_FILE="${OPUS_DB_DUMP_DIR}/${DUMPED}.dump"
    if [[ ! -f ${DUMP_FILE} ]]; then
        echo "${DUMP_FILE} does not exist. Run dump_db.sh ${DUMPED} first."
        exit 1
    fi
    # Before anything is loaded: a schema the import cannot open cannot be deployed.
    postgresql_schema_name_is_usable "${DATABASE}" || exit 1
    postgresql_password_file
    STATUS=0
    postgresql_schema_exists "${OPUS_PEER_DB_HOST}" "${DATABASE}" || STATUS=$?
    if [[ ${STATUS} -eq 2 ]]; then
        exit 1
    fi
    # A target the peer already has is refused, in words: loading over a schema somebody
    # is serving would replace it while they read it.
    if [[ ${STATUS} -eq 0 ]]; then
        echo "${OPUS_DB_DATABASE} on ${OPUS_PEER_DB_HOST} already has the schema ${DATABASE},"
        echo "and this load creates a schema rather than loading over one. Load the dump"
        echo "under a name the peer does not have:"
        echo
        echo "    $(basename "$0") ${DUMPED} <another name>"
        echo
        echo "To replace ${DATABASE} instead, stop every worker that serves it, drop it"
        echo "(DROP SCHEMA ... CASCADE), run this again, then empty the shared cache by"
        echo "restarting memcached and start the workers. The sessions and carts stored in"
        echo "${DATABASE} are not carried over: they go with it."
        exit 1
    fi
    # Before anything is loaded: a server older than the dump's, or a pg_restore later
    # than the server, would fail the load part way.
    postgresql_versions_fit "${DUMP_FILE}" "${OPUS_PEER_DB_HOST}" || exit 1
    echo "Loading ${DATABASE} into ${OPUS_DB_DATABASE} on ${OPUS_PEER_DB_HOST} from ${DUMP_FILE}"
    load_postgresql_schema "${DUMP_FILE}" "${OPUS_PEER_DB_HOST}" "${DATABASE}"
    exit 0
fi

SQLDUMP="${OPUS_DB_DUMP_DIR}/${DUMPED}.sql"

if [[ ! -f ${SQLDUMP} ]]; then
    echo "${SQLDUMP} does not exist. Run dump_db.sh ${DUMPED} first."
    exit 1
fi

echo "Loading ${DATABASE} onto ${OPUS_PEER_DB_HOST} from ${SQLDUMP}"
# The database is created first because a dump holds no CREATE DATABASE, and the load
# needs something to select. It fails if the database is already there, which is the
# refusal to want: loading over a database somebody is serving would replace it row by
# row while they read it.
echo "CREATE DATABASE ${DATABASE};" \
    | mysql -u"${OPUS_DB_USER}" -p"${OPUS_DB_PASSWORD}" -h "${OPUS_PEER_DB_HOST}"
# A view's definer names an account of the first server, which the second may not have
# and which only an account with SET_USER_ID may name. The obs_general view runs with its
# reader's rights (SQL SECURITY INVOKER), so the clause is dropped from the dump as it is
# read: only from the line mysqldump writes it on, which starts with the clause, so a
# row's text that happens to hold the same words is loaded as it was dumped.
set -o pipefail
sed -e '/^\/\*!50013 DEFINER=/s/ DEFINER=`[^`]*`@`[^`]*`//' "${SQLDUMP}" \
    | mysql -u"${OPUS_DB_USER}" -p"${OPUS_DB_PASSWORD}" -h "${OPUS_PEER_DB_HOST}" \
        "${DATABASE}"
