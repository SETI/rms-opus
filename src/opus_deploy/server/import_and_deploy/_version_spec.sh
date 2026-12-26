# This file should only be used with "source"
#
# What a deploy installs, from the <version_spec> its command line names.
#
# A version spec is one of:
#
#   a PEP 440 specifier, appended to the distribution name and installed from PyPI:
#   "==<release>" for a release, ">=<release>" and the like for the newest that matches;
#
#   "@" and a git ref -- a branch, a tag or a commit -- installed from the rms-opus
#   repository (OPUS_GIT_REPOSITORY): "@<branch, tag or commit>", such as "@my-branch".
#   This is how a branch with no release is deployed. pip builds it from a clone, so the
#   server needs git and access to the repository, and the installation reports a
#   development version;
#
#   "@ git+<repository>@<ref>", pip's own direct reference with the distribution name
#   left off, such as "@ git+https://github.com/SETI/rms-opus.git@my-branch". It names
#   the same revision as the short form, and it is the form a chain that takes only a
#   PEP 440 specifier passes to pip intact, because that chain appends whatever it is
#   given to the distribution name;
#
#   empty, for the newest release on PyPI.
#
# Defines these functions and the repository, and runs nothing else, so a test can
# source it.
#
# is_version_spec <argument>
#     Returns 0 when the argument is a version spec other than empty: it begins with a
#     PEP 440 operator (= < > ! ~); or it is "@" followed by a git ref made of letters,
#     digits, ".", "_", "/" and "-" that does not begin with "-"; or it is "@", an
#     optional space, "git+https://", a repository path of the same characters, "@" and
#     such a ref. Neither git form may hold "..". Returns 1 otherwise.
#
# check_version_spec <script name> [<version spec>]
#     Returns 0 when the spec is empty or a version spec. Otherwise prints an error
#     naming the script and both forms, and returns 1, so a mistyped spec is refused
#     before anything runs rather than by pip once the installation is half built.
#
# opus_requirement [<version spec>] [<brand>]
#     Prints the requirement pip installs for the spec: "rms-opus<specifier>" for a
#     PEP 440 specifier or none, "rms-opus @ git+<OPUS_GIT_REPOSITORY>@<ref>" for a git
#     ref, and "rms-opus @ git+<repository>@<ref>" for a direct reference. The brand
#     chooses the distribution's extra, which brings that brand's driver: with MySQL
#     the distribution is "rms-opus[mysql]", and with PostgreSQL "rms-opus[postgresql]".
#     With no brand, or any other, it is "rms-opus", which has neither driver.
#
# version_spec_revision <version spec>
#     Prints the revision a git spec names: "<ref>" for the short form and
#     "<repository>@<ref>" for a direct reference.

#: The repository a git ref is installed from.
OPUS_GIT_REPOSITORY=https://github.com/SETI/rms-opus.git

#: A git ref: letters, digits, ".", "_", "/" and "-", not beginning with "-".
_GIT_REF='[A-Za-z0-9._/][A-Za-z0-9._/-]*'

is_version_spec() {
    local argument=$1
    if [[ ${argument} == [=\<\>\!~]* ]]; then
        return 0
    fi
    if [[ ${argument} == *..* ]]; then
        return 1
    fi
    if [[ ${argument} =~ ^@${_GIT_REF}$ ]]; then
        return 0
    fi
    if [[ ${argument} =~ ^@\ ?git\+https://${_GIT_REF}@${_GIT_REF}$ ]]; then
        return 0
    fi
    return 1
}

version_spec_revision() {
    local revision=${1#@}
    revision=${revision# }
    echo "${revision#git+}"
}

check_version_spec() {
    local script=$1
    local spec=${2:-}
    if [[ -z ${spec} ]] || is_version_spec "${spec}"; then
        return 0
    fi
    echo "ERROR: ${script}: '${spec}' is not a version spec. Give a PEP 440 specifier,"
    echo "       such as '==3.25.0', or '@' and a git branch, tag or commit, such as"
    echo "       '@my-branch'."
    return 1
}

opus_requirement() {
    local spec=${1:-}
    local distribution=rms-opus
    local revision
    case ${2:-} in
        MySQL)
            distribution='rms-opus[mysql]'
            ;;
        PostgreSQL)
            distribution='rms-opus[postgresql]'
            ;;
    esac
    if [[ ${spec} == @* ]]; then
        revision=$(version_spec_revision "${spec}")
        if [[ ${revision} == https://* ]]; then
            echo "${distribution} @ git+${revision}"
        else
            echo "${distribution} @ git+${OPUS_GIT_REPOSITORY}@${revision}"
        fi
    else
        echo "${distribution}${spec}"
    fi
}
