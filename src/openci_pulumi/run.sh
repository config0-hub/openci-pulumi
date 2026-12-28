#!/bin/sh
set -eu
unset PYTHONPATH PYTHONHOME
: "${AWS_ACCESS_KEY_ID:?missing target key}" "${AWS_SECRET_ACCESS_KEY:?missing target secret}"
: "${EXECUTION_ID:?missing execution id}" "${PULUMI_OPERATION:?missing operation}"
case "$METHOD/$PULUMI_OPERATION" in
    create/preview|create/up|create/drift|create/destroy-preview|destroy/destroy) ;;
    *) echo "Unexpected Config0 method and Pulumi operation" >&2; exit 1 ;;
esac
python3 -I bootstrap.py
exec .runtime/bin/openci-pulumi run "$PULUMI_OPERATION" \
    --project-dir "${PULUMI_PROJECT_DIR:?}" --backend "${PULUMI_BACKEND_URL:?}" \
    --region "${AWS_DEFAULT_REGION:?}" --stack "${PULUMI_STACK:?}" --account "${PULUMI_ACCOUNT:?}"
