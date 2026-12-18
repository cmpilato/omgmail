#!/bin/bash

TARGETS="omgmail"

if [ "$1" == "--check-only" ]; then
    RUFF_CHECK_ARGS=""
    RUFF_FORMAT_ARGS=" --check"
else
    RUFF_CHECK_ARGS=" --fix"
    RUFF_FORMAT_ARGS=""
fi

ruff check ${TARGETS} ${RUFF_CHECK_ARGS} && ruff format ${TARGETS} ${RUFF_FORMAT_ARGS} && mypy ${TARGETS} && pytest .
