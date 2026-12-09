#!/bin/sh
# Usage: add_release_tag.sh tagname "Annotated message"
git tag -a $1 -m "$2"
git push origin $1
