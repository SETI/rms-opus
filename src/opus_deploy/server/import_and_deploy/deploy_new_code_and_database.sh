#!/bin/bash
#
# Deploy a release together with the database it imported.
#
# This is the deploy to use whenever the database has been rebuilt -- which is every
# release that changes the table schemas, because such a release cannot read a
# database the previous one imported. The import that built that database ran under
# its own installation of the same release (run_full_opus_import.sh); this builds a
# fresh installation naming that database and switches to it.
#
# The layout it works in:
#    /opt/opus/staged/<database>_<timestamp>/   an installation: opus_venv, opus.toml
#                                              and the wsgi.py symlink
#    /opt/opus/deployed                         a symlink to the one being served
#
# An installation is a virtualenv with the released rms-opus distribution in it, not
# a checkout: nothing here builds from source, and nothing on the server needs one.
# These scripts are themselves part of the distribution, written out with
# `opus_deploy_scripts`; run them from that copy rather than from inside an
# installation, which a deploy replaces.
#
set -e

echo "*** Starting CODE & DATABASE OPUS deploy ***"
echo

if [[ $# < 1 || $# > 2 ]]; then
    echo "Usage: deploy_new_code_and_database.sh <database_name> [<version_spec>]"
    echo
    echo "  <version_spec>  a PEP 440 specifier appended to the distribution name,"
    echo "                  for example '==3.23.0', or '@' and a git branch, tag or"
    echo "                  commit to install an unreleased revision, for example"
    echo "                  '@my-branch'. Omit it to install the newest release."
    exit 1
fi

export OPUS_DB_NAME=$1
export OPUS_VERSION_SPEC=${2:-}

export IMPORT_SCRIPT_DIR=$( cd -- "$( dirname -- "${BASH_SOURCE[0]}" )" &> /dev/null && pwd )

export SCRIPT_DIR=`dirname ${IMPORT_SCRIPT_DIR}`
export SECRETS_DIR=${SCRIPT_DIR}/secrets

source ${IMPORT_SCRIPT_DIR}/_version_spec.sh
if ! check_version_spec deploy_new_code_and_database.sh "${OPUS_VERSION_SPEC}"; then
    exit 1
fi

source ${IMPORT_SCRIPT_DIR}/_read_deploy_env.sh
# One deploy at a time: held from before the served schema is read until the promotion
# is done, and released when this script exits.
source ${IMPORT_SCRIPT_DIR}/_deploy_lock.sh
if ! take_deploy_lock "${OPUS_DIR}/deploy.lock"; then
    echo "*** ABORTING: nothing was changed ***"
    exit 1
fi
source ${IMPORT_SCRIPT_DIR}/_activate_deploy_venv.sh
source ${IMPORT_SCRIPT_DIR}/_chain_version.sh

export OPUS_LOG_DIR=${OPUS_DIR}/opus_logs
export OPUS_SRC_DIR=${OPUS_DIR}/staged
# Every build gets a directory of its own, named for the database it serves and the
# moment it was built. Nothing is built over: the installation being served is still
# there afterwards, which is what makes a bad deploy a switch back rather than a
# rebuild.
export OPUS_DIR_NAME=${OPUS_DB_NAME}_`date +%Y%m%dT%H%M%S`
INSTALL_DIR=${OPUS_SRC_DIR}/${OPUS_DIR_NAME}
source ${IMPORT_SCRIPT_DIR}/_promote_steps.sh
# The sessions and carts are carried over within one brand and one database, so a deploy
# does not move the site from one brand, or one PostgreSQL database, to another.
if ! check_served_database "${OPUS_DIR}/deployed/opus.toml"; then
    echo "       The sessions and carts of the schema being served cannot be carried over to"
    echo "       ${OPUS_DB_NAME}, so this deploy does not switch between the two."
    echo "*** ABORTING: nothing was built or switched ***"
    exit 1
fi
export OPUS_PREVIOUS_DB_NAME=$(previous_db_name "${OPUS_DIR}/deployed/opus.toml" "${OPUS_DB_NAME}")
echo "Sessions and carts carried over from: ${OPUS_PREVIOUS_DB_NAME:-(none)}"

mkdir -p ${OPUS_LOG_DIR}
# The application's log outlives the installation that wrote it, so a file left by a
# deploy that ran as another account is made writable again rather than being an
# installation that starts and cannot log.
if [ -f ${OPUS_LOG_DIR}/opus_log.txt ]; then
    if ! sudo chmod ug+w ${OPUS_LOG_DIR}/opus_log.txt; then
        echo "ERROR: could not make ${OPUS_LOG_DIR}/opus_log.txt writable: sudo refused,"
        echo "       as after a mistyped password, or chmod failed."
        echo "*** ABORTING: nothing was built or switched ***"
        exit 1
    fi
fi
mkdir -p ${OPUS_SRC_DIR}

echo "Hostname:" ${HOSTNAME}
echo
echo "Version spec:" "${OPUS_VERSION_SPEC:-(newest release)}"
echo
echo "PDS3_HOLDINGS_DIR: ${PDS3_HOLDINGS_DIR}"
echo "PDS4_HOLDINGS_DIR: ${PDS4_HOLDINGS_DIR}"
echo
echo "OPUS_LOG_DIR: ${OPUS_LOG_DIR}"
echo "Staging into: ${INSTALL_DIR}"
echo
echo "OPUS_DB_NAME: ${OPUS_DB_NAME}"
echo

# Get sudo password input and cached, before anything long runs: the switch at the
# end needs it, and being asked for it then would leave a built installation waiting
# on a prompt nobody is watching. A password sudo does not accept ends the deploy here,
# saying so, rather than at the switch.
if ! sudo -v; then
    echo "ERROR: sudo did not accept a password, and the switch at the end needs it."
    echo "*** ABORTING: nothing was built or switched ***"
    exit 1
fi

# Everything from here to the switch happens beside the running installation, which
# goes on serving.
source ${IMPORT_SCRIPT_DIR}/_opus_setup_environment.sh

# Before anything writes to the database: it must be one this release imported and
# finished, its schema_version row holding the release's version in the ready state.
source ${IMPORT_SCRIPT_DIR}/_check_schema_version.sh
if ! check_schema_version; then
    echo "*** ABORTING: nothing was written to ${OPUS_DB_NAME} ***"
    exit 1
fi

pip install mod-wsgi

# Django's contrib tables (sessions, auth, contenttypes, admin). The OPUS tables
# are created from scratch by the import and have no migrations. `opus_manage` is
# Django's own command line with the settings module already named, so OPUS_CONFIG,
# which _opus_setup_environment.sh exported, is all it needs.
opus_manage migrate
opus_manage collectstatic --noinput

# The import finalized the database. This reloads the dictionary, and empties the
# search tables of any searches made while the staged installation was being tried out.
opus_import --import-dictionary --reset-search-tables

# The staged installation is complete. Carry the sessions and carts over from the
# schema being served, switch to it, empty the shared cache, restart the workers, and
# warm the landing page.
source ${IMPORT_SCRIPT_DIR}/_promote.sh

echo
echo "*** New code and database deployed! ***"
