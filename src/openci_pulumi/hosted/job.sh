#!/bin/sh
set -eu
unset PYTHONPATH PYTHONHOME
(
    unset OPENCI_PULUMI_JOB AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN
    unset AWS_CONTAINER_CREDENTIALS_RELATIVE_URI AWS_CONTAINER_CREDENTIALS_FULL_URI
    python3 -I bootstrap.py
) > /dev/null 2>&1 || { echo 'Bootstrap failed'; exit 1; }
exec .runtime/bin/python -I -m openci_pulumi.hosted.worker
