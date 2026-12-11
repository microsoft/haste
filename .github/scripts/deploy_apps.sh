#!/bin/bash
set -e
set -o pipefail

if [ "$#" -lt 4 ] || [ "$#" -gt 15 ]; then
    echo "Usage: $0 <tenant_id> <subscription_id> <resource_prefix> <location> [random_suffix] [acr_name] [training_image_tag] [imageprep_image_tag] [environment] [app_tag] [batch_account] [shared_resource_group] [static_app_domain] [email_connection_string] [component]"
    echo "  component: all (default) | funcapi | funcqueue | titiler | swa"
    exit 1
fi

TENANT_ID=$1
SUBSCRIPTION_ID=$2
RESOURCE_PREFIX=$3
LOCATION=$4
RANDOM_SUFFIX=$5
ACR_NAME=$6
TRAINING_IMAGE_TAG=$7
IMAGEPREP_IMAGE_TAG=$8
ENVIRONMENT=$9
APP_TAG=${10}
BATCH_ACCOUNT=${11}
SHARED_RESOURCE_GROUP=${12}
STATIC_APP_DOMAIN=${13:-FIXME}
EMAIL_CONNECTION_STRING=${14}
COMPONENT=${15:-all}

PY_BIN=${PYTHON:-$(command -v python3 || command -v python)}
if [[ "$COMPONENT" == "all" || "$COMPONENT" == "funcapi" || "$COMPONENT" == "funcqueue" ]]; then
    RESOLVED_LIMITS=$("$PY_BIN" "$(dirname "$0")/resolve_size_limits.py")
    while IFS='=' read -r key value; do
        export "$key=$value"
    done <<< "$RESOLVED_LIMITS"
fi

az config set core.login_experience_v2=off
az config set extension.use_dynamic_install=yes_without_prompt
az config set extension.dynamic_install_allow_preview=true

# Skip az login since GitHub Actions already authenticated
# az login --tenant "$TENANT_ID"
az account set --subscription "$SUBSCRIPTION_ID"

RESOURCE_GROUP="${RESOURCE_PREFIX}-haste-${RANDOM_SUFFIX}-rg"
FUNCTION_API="${RESOURCE_PREFIX}haste${RANDOM_SUFFIX}func"
FUNCTION_TITILER_API="${RESOURCE_PREFIX}hastetitiler${RANDOM_SUFFIX}func"
FUNCTION_QUEUE_API="${RESOURCE_PREFIX}hastequeue${RANDOM_SUFFIX}func"
STATIC_WEB_APP="${RESOURCE_PREFIX}haste${RANDOM_SUFFIX}swa"
STORAGE_ACCOUNT="${RESOURCE_PREFIX}haste${RANDOM_SUFFIX}sa"
USER_MANAGED_IDENTITY="${RESOURCE_PREFIX}-haste-${RANDOM_SUFFIX}-umi"
TRAINING_DOCKER_IMAGE="hastetraining:${TRAINING_IMAGE_TAG}"
IMAGEPREP_DOCKER_IMAGE="hasteimageryprep:${IMAGEPREP_IMAGE_TAG}"
BATCH_POOL_ID="${RESOURCE_PREFIX}-haste-${RANDOM_SUFFIX}-pool"
# Batch pool wiring. Defaults reproduce the legacy single-pool behavior; set the
# corresponding GitHub Environment variables to point an environment at
# pre-created shared pools (see docs/configuration.md).
#   *_POOL_ID   - the pool used when no candidate list is supplied. It is also
#                 the default Batch *job* id, so it must be identical across the
#                 api and queues apps or status lookups miss the job.
#   *_POOL_IDS  - ordered candidate lists for capacity-aware routing.
BATCH_TRAINING_POOL_ID="${BATCH_TRAINING_POOL_ID:-$BATCH_POOL_ID}"
BATCH_IMAGERYPREP_POOL_ID="${BATCH_IMAGERYPREP_POOL_ID:-$BATCH_POOL_ID}"
BATCH_TRAINING_POOL_IDS="${BATCH_TRAINING_POOL_IDS:-}"
BATCH_INFERENCE_POOL_IDS="${BATCH_INFERENCE_POOL_IDS:-}"
BATCH_IMAGERYPREP_POOL_IDS="${BATCH_IMAGERYPREP_POOL_IDS:-}"
BATCH_USE_SAS="${BATCH_USE_SAS:-false}"
BATCH_MANAGE_POOLS="${BATCH_MANAGE_POOLS:-true}"
# Data publishing feature flag. Mirrors the `publishingEnabled` param in
# infra/modules/functions.bicep so both deploy paths agree; defaults off.
PUBLISHING_ENABLED="${PUBLISHING_ENABLED:-false}"
# Planetary Computer publishing target. Mirrors the pc* params in
# infra/modules/functions.bicep; default off / unset.
PC_PROVIDER_ENABLED="${PC_PROVIDER_ENABLED:-false}"
PC_GEOCATALOG_URL="${PC_GEOCATALOG_URL:-}"
PC_EXPLORER_URL="${PC_EXPLORER_URL:-}"
PC_INGESTION_SOURCE="${PC_INGESTION_SOURCE:-}"
PC_COLLECTION_PREFIX="${PC_COLLECTION_PREFIX:-haste-}"
PC_PUBLISHING_LICENSE="${PC_PUBLISHING_LICENSE:-CC-BY-4.0}"
# Attribution: organization operating this deployment (STAC processor provider).
PUBLISHING_ORGANIZATION_NAME="${PUBLISHING_ORGANIZATION_NAME:-}"
PUBLISHING_ORGANIZATION_URL="${PUBLISHING_ORGANIZATION_URL:-}"
PUBLISH_STORAGE_ACCOUNT_URL="${PUBLISH_STORAGE_ACCOUNT_URL:-}"
PUBLISH_BLOB_CONTAINER="${PUBLISH_BLOB_CONTAINER:-}"
PUBLISH_EXPLORER_RENDER_ENABLED="${PUBLISH_EXPLORER_RENDER_ENABLED:-true}"
MAPS_ACCOUNT="${RESOURCE_PREFIX}haste${RANDOM_SUFFIX}maps"
API_MANAGEMENT="${RESOURCE_PREFIX}-haste-${RANDOM_SUFFIX}-apim"
# A function app whose main or SCM site denies traffic by default gets a
# temporary allow rule for this runner while `func` publishes it, removed right
# after. The shared prefix also marks rules that a failed run left behind.
DEPLOY_RULE_PREFIX="haste-ci-"
DEPLOY_RULE_NAME="${DEPLOY_RULE_PREFIX}${GITHUB_RUN_ID:-manual}-${GITHUB_RUN_ATTEMPT:-1}"
DEPLOY_RUNNER_IP=""
DEPLOY_ACCESS_APPS=()
GDAL_RUNTIME_PENDING_APPS=()
FIXED_TAGS="project=haste created_by=deploy_apps"
DYNAMIC_TAGS="env=${ENVIRONMENT} deployed_version=${APP_TAG}"
EMAIL_SENDER="DoNotReply@notifications.${STATIC_APP_DOMAIN}"


# For Function Apps, use the 'tags.' prefix for each tag (iteration.tags)
AZ_FUNCTIONAPP_TAGS=$(for tag in $FIXED_TAGS $DYNAMIC_TAGS; do echo -n "tags.${tag} "; done)

# For Static Web Apps, use plain tags (no prefix)
AZ_RESOURCE_TAGS="${FIXED_TAGS} ${DYNAMIC_TAGS}"


network_baseline() {
    "$PY_BIN" "$(dirname "$0")/function_network_baseline.py" "$@"
}

function_config() {
    az functionapp config show --name "$1" --resource-group "$RESOURCE_GROUP" --output json
}

scm_site_flag() {
    if [ "$1" = "scm" ]; then echo true; else echo false; fi
}

# Remove every temporary deploy rule from both sites of an app: this run's own
# rule once publishing finishes, and any rule a failed run left behind.
remove_deploy_access() {
    local FUNCTION_NAME=$1
    local RULES SITE RULE FAILED=0
    RULES=$(function_config "$FUNCTION_NAME" | network_baseline rules --prefix "$DEPLOY_RULE_PREFIX") || return 1
    while IFS=$'\t' read -r SITE RULE; do
        [ -n "$RULE" ] || continue
        az functionapp config access-restriction remove \
            --name "$FUNCTION_NAME" \
            --resource-group "$RESOURCE_GROUP" \
            --rule-name "$RULE" \
            --scm-site "$(scm_site_flag "$SITE")" \
            --output none || FAILED=1
    done <<< "$RULES"
    return "$FAILED"
}

# Sites that allow by default are left alone: adding an allow rule there would
# switch them to deny-by-default.
open_deploy_access() {
    local FUNCTION_NAME=$1
    local SITES SITE
    SITES=$(function_config "$FUNCTION_NAME" | network_baseline deny-sites)
    if [ -z "$SITES" ]; then
        return 0
    fi
    if [ -z "$DEPLOY_RUNNER_IP" ]; then
        DEPLOY_RUNNER_IP=$(curl --fail --silent --show-error --max-time 30 https://api.ipify.org)
        network_baseline public-ipv4 "$DEPLOY_RUNNER_IP" || {
            echo "ERROR: Could not resolve this runner's public IPv4 address." >&2
            return 1
        }
    fi
    if ! is_deploy_access_app "$FUNCTION_NAME"; then
        DEPLOY_ACCESS_APPS+=("$FUNCTION_NAME")
    fi
    remove_deploy_access "$FUNCTION_NAME"
    for SITE in $SITES; do
        echo "Allowing this runner on the $SITE site of $FUNCTION_NAME while it publishes..."
        az functionapp config access-restriction add \
            --name "$FUNCTION_NAME" \
            --resource-group "$RESOURCE_GROUP" \
            --rule-name "$DEPLOY_RULE_NAME" \
            --action Allow \
            --ip-address "${DEPLOY_RUNNER_IP}/32" \
            --priority 90 \
            --scm-site "$(scm_site_flag "$SITE")" \
            --output none
    done
}

is_deploy_access_app() {
    local APP
    for APP in "${DEPLOY_ACCESS_APPS[@]}"; do
        if [ "$APP" = "$1" ]; then
            return 0
        fi
    done
    return 1
}

forget_deploy_access_app() {
    local APP
    local KEPT=()
    for APP in "${DEPLOY_ACCESS_APPS[@]}"; do
        if [ "$APP" != "$1" ]; then
            KEPT+=("$APP")
        fi
    done
    DEPLOY_ACCESS_APPS=("${KEPT[@]}")
}

forget_gdal_runtime_pending_app() {
    local APP=$1
    local APP_PENDING
    local KEPT=()
    for APP_PENDING in "${GDAL_RUNTIME_PENDING_APPS[@]}"; do
        if [ "$APP_PENDING" != "$APP" ]; then
            KEPT+=("$APP_PENDING")
        fi
    done
    GDAL_RUNTIME_PENDING_APPS=("${KEPT[@]}")
}

# Rule updates can fail transiently (a concurrent change to the site config,
# throttling), so a removal is retried before it counts as failed.
retry_remove_deploy_access() {
    local ATTEMPT
    for ATTEMPT in 1 2 3; do
        if remove_deploy_access "$1"; then
            return 0
        fi
        if [ "$ATTEMPT" -lt 3 ]; then
            sleep $((ATTEMPT * 5))
        fi
    done
    return 1
}

# The code is already published at this point, so a rule that cannot be
# removed yet does not stop the deployment: the app stays on the list and the
# exit handler tries again.
close_deploy_access() {
    local FUNCTION_NAME=$1
    if ! is_deploy_access_app "$FUNCTION_NAME"; then
        return 0
    fi
    if retry_remove_deploy_access "$FUNCTION_NAME"; then
        forget_deploy_access_app "$FUNCTION_NAME"
    else
        echo "WARNING: Could not remove the temporary deploy rules from '$FUNCTION_NAME' yet; trying again when the deployment ends." >&2
    fi
}

# Runs on every exit, so a failed publish never leaves its runner rule behind.
# A rule that survives every retry fails the run, even one that otherwise
# succeeded, because it leaves the app open to the runner's address.
cleanup_deploy_access() {
    local STATUS=$?
    local FUNCTION_NAME
    for FUNCTION_NAME in "${GDAL_RUNTIME_PENDING_APPS[@]}"; do
        if ! az functionapp config appsettings set \
            --name "$FUNCTION_NAME" \
            --resource-group "$RESOURCE_GROUP" \
            --settings "HASTE_GDAL_RUNTIME_REQUIRED=true" \
            --output none; then
            echo "ERROR: Could not restore fail-closed GDAL runtime enforcement on '$FUNCTION_NAME'." >&2
            STATUS=1
            continue
        fi
        if ! az functionapp restart \
            --name "$FUNCTION_NAME" \
            --resource-group "$RESOURCE_GROUP"; then
            echo "ERROR: Could not restart '$FUNCTION_NAME' after restoring GDAL runtime enforcement." >&2
            STATUS=1
        fi
    done
    for FUNCTION_NAME in "${DEPLOY_ACCESS_APPS[@]}"; do
        if ! retry_remove_deploy_access "$FUNCTION_NAME"; then
            echo "ERROR: Could not remove the temporary deploy rules from '$FUNCTION_NAME'. Remove its access rules named ${DEPLOY_RULE_PREFIX}* by hand." >&2
            STATUS=1
        fi
    done
    exit "$STATUS"
}

# Keep an app reachable only from the APIM subnet: both sites deny by default,
# the main site allows only that subnet, and SCM never inherits main-site rules.
# Any other allow rule fails the deployment instead of being deleted, so a
# person decides what it was for.
ensure_network_baseline() {
    local FUNCTION_NAME=$1
    local SUBNET_ID CONFIG SITE
    echo "Enforcing the inbound network baseline on $FUNCTION_NAME..."
    SUBNET_ID=$(az apim show \
        --name "$API_MANAGEMENT" \
        --resource-group "$RESOURCE_GROUP" \
        --query "virtualNetworkConfiguration.subnetResourceId" \
        --output tsv)
    if [ -z "$SUBNET_ID" ]; then
        echo "ERROR: APIM '$API_MANAGEMENT' has no VNet integration subnet, so '$FUNCTION_NAME' cannot be limited to it." >&2
        return 1
    fi
    remove_deploy_access "$FUNCTION_NAME"
    CONFIG=$(function_config "$FUNCTION_NAME")
    if ! printf '%s' "$CONFIG" | network_baseline has-subnet-rule --subnet "$SUBNET_ID"; then
        az functionapp config access-restriction add \
            --name "$FUNCTION_NAME" \
            --resource-group "$RESOURCE_GROUP" \
            --rule-name "AllowSubnet-1" \
            --action Allow \
            --subnet "$SUBNET_ID" \
            --priority 100 \
            --description "Managed by HASTE security baseline" \
            --output none
    fi
    az functionapp config access-restriction set \
        --name "$FUNCTION_NAME" \
        --resource-group "$RESOURCE_GROUP" \
        --default-action Deny \
        --scm-default-action Deny \
        --use-same-restrictions-for-scm-site false \
        --output none
    CONFIG=$(function_config "$FUNCTION_NAME")
    SITE=$(az functionapp show --name "$FUNCTION_NAME" --resource-group "$RESOURCE_GROUP" --output json)
    if ! printf '{"config": %s, "site": %s}' "$CONFIG" "$SITE" \
        | network_baseline verify --subnet "$SUBNET_ID" >&2; then
        echo "ERROR: '$FUNCTION_NAME' does not meet the inbound network baseline (see above); fix it before deploying." >&2
        return 1
    fi
}


deploy_function() {
    local FUNCTION_NAME=$1
    local FUNCTION_DIR=$2
    local SET_APPSETTINGS=${3:-true}
    local NETWORK_BASELINE=${4:-false}

    echo "+--------------------------------------------------+"
    echo "Deploying function app: $FUNCTION_NAME"
    echo "+--------------------------------------------------+"

    if [ "$NETWORK_BASELINE" = "true" ]; then
        ensure_network_baseline "$FUNCTION_NAME"
    fi

    # Unique, stable host id per app/slot (<=32 lowercase alnum/hyphen) so the
    # publishing reconciler TimerTrigger's host-scoped Singleton lock does not
    # collide across apps sharing storage. See data-publishing/rollout.md.
    HOST_ID=$(printf '%s' "$FUNCTION_NAME" | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9-' | cut -c1-32)
    local gdal_settings=(
        # Keep the currently running worker available while the replacement
        # package is built and published. Fail closed after publish succeeds.
        "HASTE_GDAL_RUNTIME_REQUIRED=false"
        "GDAL_VRT_ENABLE_RAWRASTERBAND=NO"
        "GDAL_VRT_ENABLE_PYTHON=NO"
        "GDAL_DRIVER_PATH=disable"
        "GDAL_DISABLE_READDIR_ON_OPEN=EMPTY_DIR"
        "CPL_VSIL_CURL_HEADER_FILE_KVP_ENABLED=NO"
    )
    if [ "$FUNCTION_NAME" = "$FUNCTION_TITILER_API" ]; then
        gdal_settings+=(
            "GDAL_SKIP=HDF4 HDF4Image HDF5 HDF5Image netCDF"
        )
    fi

    if [ "${SET_APPSETTINGS:-true}" = "true" ]; then
        local size_settings=()
        if [ "$FUNCTION_NAME" = "$FUNCTION_API" ]; then
            size_settings+=("HASTE_MAX_UPLOAD_BYTES=$HASTE_MAX_UPLOAD_BYTES")
            size_settings+=("PUBLISH_ASSESSMENT_MAX_TOTAL_BYTES=$PUBLISH_ASSESSMENT_MAX_TOTAL_BYTES")
        elif [ "$FUNCTION_NAME" = "$FUNCTION_QUEUE_API" ]; then
            size_settings+=("HASTE_MAX_IMAGERY_DOWNLOAD_BYTES=$HASTE_MAX_IMAGERY_DOWNLOAD_BYTES")
        fi

        # Get batch account key with error handling
        echo "Retrieving batch account key..."
        AZURE_BATCH_ACCOUNT_KEY=$(az batch account keys list --name "$BATCH_ACCOUNT" --resource-group "$SHARED_RESOURCE_GROUP" --query "primary" -o tsv) || {
            echo "ERROR: Failed to retrieve batch account key. Ensure service principal has 'Batch Contributor' role on batch account '$BATCH_ACCOUNT'." >&2
            exit 1
        }

        GDAL_RUNTIME_PENDING_APPS+=("$FUNCTION_NAME")
        az functionapp config appsettings set --name "$FUNCTION_NAME" --resource-group "$RESOURCE_GROUP" --settings \
            "${size_settings[@]}" \
            "${gdal_settings[@]}" \
            "env=${ENVIRONMENT}" \
            "IMAGE_QUEUE_NAME=image-layers-queue" \
            "INFERENCE_QUEUE_NAME=inference-queue" \
            "STATS_QUEUE_NAME=stats-queue" \
            "TRAIN_QUEUE_NAME=train-queue" \
            "ZIP_QUEUE_NAME=zip-queue" \
            "EMBEDDING_QUEUE_NAME=embedding-queue" \
            "IMAGERY_STORAGE_TYPE=blob" \
            "METADATA_STORAGE_TYPE=blob" \
            "ARTIFACT_STORAGE_TYPE=blob" \
            "RUNNER_TYPE=azure_batch" \
            "TITILER_ENDPOINT=/api/titiler/" \
            "QUEUE_ACCOUNT_URL=https://${STORAGE_ACCOUNT}.queue.core.windows.net" \
            "BLOB_ACCOUNT_URL=https://${STORAGE_ACCOUNT}.blob.core.windows.net" \
            "BLOB_CONTAINER=data" \
            "AZURE_BATCH_ACCOUNT_NAME=$BATCH_ACCOUNT" \
            "AZURE_BATCH_URL=https://${BATCH_ACCOUNT}.${LOCATION}.batch.azure.com" \
            "AZURE_BATCH_ACCOUNT_KEY=$AZURE_BATCH_ACCOUNT_KEY" \
            "AZURE_BATCH_IMAGERYPREP_DOCKER_IMAGE=${ACR_NAME}.azurecr.io/${IMAGEPREP_DOCKER_IMAGE}" \
            "AZURE_BATCH_DOCKER_IMAGE=${ACR_NAME}.azurecr.io/${TRAINING_DOCKER_IMAGE}" \
            "AZURE_BATCH_OUTPUT_CONTAINER_URL=https://${STORAGE_ACCOUNT}.blob.core.windows.net/data" \
            "AZURE_BATCH_TRAINING_POOL_ID=${BATCH_TRAINING_POOL_ID}" \
            "AZURE_BATCH_IMAGERYPREP_POOL_ID=${BATCH_IMAGERYPREP_POOL_ID}" \
            "AZURE_BATCH_TRAINING_POOL_IDS=${BATCH_TRAINING_POOL_IDS}" \
            "AZURE_BATCH_INFERENCE_POOL_IDS=${BATCH_INFERENCE_POOL_IDS}" \
            "AZURE_BATCH_IMAGERYPREP_POOL_IDS=${BATCH_IMAGERYPREP_POOL_IDS}" \
            "AZURE_BATCH_USE_SAS=${BATCH_USE_SAS}" \
            "AZURE_BATCH_MANAGE_POOLS=${BATCH_MANAGE_POOLS}" \
            "AZURE_BATCH_REGISTRY_SERVER=${ACR_NAME}.azurecr.io" \
            "AZURE_BATCH_REGISTRY_IMAGE=${ACR_NAME}.azurecr.io/${TRAINING_DOCKER_IMAGE}" \
            "AZURE_BATCH_REGISTRY_IDENTITY_RESOURCE_ID=/subscriptions/$SUBSCRIPTION_ID/resourceGroups/$RESOURCE_GROUP/providers/Microsoft.ManagedIdentity/userAssignedIdentities/$USER_MANAGED_IDENTITY" \
            "STATIC_APP_SUBSCRIPTION_ID=$SUBSCRIPTION_ID" \
            "STATIC_APP_RESOURCE_GROUP=$RESOURCE_GROUP" \
            "STATIC_APP_NAME=$STATIC_WEB_APP" \
            "STATIC_APP_DOMAIN=${STATIC_APP_DOMAIN}" \
            "EMAIL_CONNECTION_STRING=${EMAIL_CONNECTION_STRING}" \
            "EMAIL_SENDER=${EMAIL_SENDER}" \
            "PUBLISHING_ENABLED=${PUBLISHING_ENABLED}" \
            "PC_PROVIDER_ENABLED=${PC_PROVIDER_ENABLED}" \
            "PC_GEOCATALOG_URL=${PC_GEOCATALOG_URL}" \
            "PC_EXPLORER_URL=${PC_EXPLORER_URL}" \
            "PC_INGESTION_SOURCE=${PC_INGESTION_SOURCE}" \
            "PC_COLLECTION_PREFIX=${PC_COLLECTION_PREFIX}" \
            "PC_PUBLISHING_LICENSE=${PC_PUBLISHING_LICENSE}" \
            "PUBLISHING_ORGANIZATION_NAME=${PUBLISHING_ORGANIZATION_NAME}" \
            "PUBLISHING_ORGANIZATION_URL=${PUBLISHING_ORGANIZATION_URL}" \
            "PUBLISH_STORAGE_ACCOUNT_URL=${PUBLISH_STORAGE_ACCOUNT_URL}" \
            "PUBLISH_BLOB_CONTAINER=${PUBLISH_BLOB_CONTAINER}" \
            "PUBLISH_EXPLORER_RENDER_ENABLED=${PUBLISH_EXPLORER_RENDER_ENABLED}" \
            "AzureFunctionsWebHost__hostId=${HOST_ID}" \
            --output none
    else
        GDAL_RUNTIME_PENDING_APPS+=("$FUNCTION_NAME")
        az functionapp config appsettings set --name "$FUNCTION_NAME" --resource-group "$RESOURCE_GROUP" --settings \
            "${gdal_settings[@]}" \
            --output none
    fi
    # TiTiler reads HASTE imagery only from this storage host (plus its
    # built-in public open-data hosts). Mirrors functions.bicep; without it
    # HASTE imagery tiles fail closed.
    if [ "$FUNCTION_NAME" = "$FUNCTION_TITILER_API" ]; then
        az functionapp config appsettings set --name "$FUNCTION_NAME" --resource-group "$RESOURCE_GROUP" --settings \
            "TITILER_ALLOWED_HOSTS=${STORAGE_ACCOUNT}.blob.core.windows.net" \
            --output none
    fi

    az functionapp restart --name "$FUNCTION_NAME" --resource-group "$RESOURCE_GROUP"

    # Function apps publish via `func` -> remote pip install on Azure, so the
    # editable hastegeo default in requirements.txt (used by docker-compose)
    # must be swapped for the published wheel. Apps without a hastegeo line
    # (e.g. titiler) are left untouched.
    local PINNED_HASTEGEO=""
    if [ -n "${HASTEGEO_WHEEL_URL:-}" ] && grep -qE '^[[:space:]]*#?[[:space:]]*(-e[[:space:]]+[^[:space:]]*hastelib|hastegeo[[:space:]]*@)' "$FUNCTION_DIR/requirements.txt" 2>/dev/null; then
        echo "Pinning hastegeo wheel for $FUNCTION_NAME: $HASTEGEO_WHEEL_URL"
        python3 "$(dirname "$0")/set_hastegeo_source.py" --mode wheel --url "$HASTEGEO_WHEEL_URL" "$FUNCTION_DIR/requirements.txt"
        PINNED_HASTEGEO="${HASTEGEO_VERSION:-}"
    fi

    echo "Deploying function code..."
    open_deploy_access "$FUNCTION_NAME"
    local PACKAGE_SHA256=""
    if [ -n "${HASTE_FUNCTION_PACKAGE_DIR:-}" ]; then
        local PACKAGE_NAME PACKAGE_PATH CHECKSUM_PATH
        case "$FUNCTION_NAME" in
            "$FUNCTION_API") PACKAGE_NAME="hastefuncapi" ;;
            "$FUNCTION_QUEUE_API") PACKAGE_NAME="hastefuncqueues" ;;
            "$FUNCTION_TITILER_API") PACKAGE_NAME="titilerfuncapi" ;;
            *)
                echo "ERROR: No prebuilt package mapping for '$FUNCTION_NAME'." >&2
                return 1
                ;;
        esac
        PACKAGE_PATH="$HASTE_FUNCTION_PACKAGE_DIR/$PACKAGE_NAME.zip"
        CHECKSUM_PATH="$HASTE_FUNCTION_PACKAGE_DIR/$PACKAGE_NAME.sha256"
        if [ ! -f "$PACKAGE_PATH" ] || [ ! -f "$CHECKSUM_PATH" ]; then
            echo "ERROR: Prebuilt Function App package or checksum is missing for $PACKAGE_NAME." >&2
            return 1
        fi
        (
            cd "$HASTE_FUNCTION_PACKAGE_DIR"
            sha256sum --check "$PACKAGE_NAME.sha256"
        )
        PACKAGE_SHA256=$(awk '{print $1}' "$CHECKSUM_PATH")
        echo "Deploying verified prebuilt package $PACKAGE_NAME ($PACKAGE_SHA256)..."
        az functionapp deployment source config-zip \
            --name "$FUNCTION_NAME" \
            --resource-group "$RESOURCE_GROUP" \
            --src "$PACKAGE_PATH" \
            --build-remote false \
            --output none
    else
        # A non-zero exit can represent a package/build/deployment failure. Do
        # not convert it into a success-shaped warning: set -e propagates it.
        (
            cd "$FUNCTION_DIR"
            func azure functionapp publish "$FUNCTION_NAME" \
                --python \
                --build remote \
                --verbose
        )
    fi
    close_deploy_access "$FUNCTION_NAME"
    echo "Function deployment completed successfully."

    az functionapp config appsettings set \
        --name "$FUNCTION_NAME" \
        --resource-group "$RESOURCE_GROUP" \
        --settings "HASTE_GDAL_RUNTIME_REQUIRED=true" \
        --output none
    az functionapp restart --name "$FUNCTION_NAME" --resource-group "$RESOURCE_GROUP"
    forget_gdal_runtime_pending_app "$FUNCTION_NAME"

    # Blob and queue access is identity-based. Drop the account-key
    # connection string left behind by earlier deployments, only once code
    # that no longer needs it is running.
    if [ "${SET_APPSETTINGS:-true}" = "true" ]; then
        az functionapp config appsettings set \
            --name "$FUNCTION_NAME" --resource-group "$RESOURCE_GROUP" \
            --settings "TEMP_DATA_PATH=/tmp" "DATA_PATH=/tmp" \
            --output none
        # Clear only the retired HASTE mount, never the share or unrelated mounts.
        local OLD_MOUNT
        OLD_MOUNT=$(az webapp config storage-account list \
            --name "$FUNCTION_NAME" --resource-group "$RESOURCE_GROUP" \
            --output json | jq -r '
                if type != "array" then error("Unexpected mount response") else
                  [ .[] | select(.name == "data") ] as $mounts |
                  if ($mounts | length) == 0 then ""
                  elif ($mounts | length) == 1 and
                       ($mounts[0].value.mountPath | type) == "string" then
                    $mounts[0].value.mountPath
                  else error("Invalid HASTE data mount")
                  end
                end')
        if [ "$OLD_MOUNT" = "/data" ]; then
            az webapp config storage-account delete \
                --name "$FUNCTION_NAME" --resource-group "$RESOURCE_GROUP" \
                --custom-id data --output none
        elif [ -n "$OLD_MOUNT" ]; then
            echo "ERROR: Unexpected HASTE data mount path; refusing removal." >&2
            return 1
        fi
        az functionapp config appsettings delete --name "$FUNCTION_NAME" --resource-group "$RESOURCE_GROUP" \
            --setting-names BLOB_CONNECTION_STRING \
            --output none
    fi

    # Record the wheel this app actually installed. Nothing else on the app
    # says which hastegeo it is running -- the wheel is pinned into
    # requirements.txt at deploy time and then forgotten -- so a blank
    # hastegeo_version on the next deploy silently moves the app to latest
    # stable. This tag is the record a future deploy can read back to offer
    # "keep the deployed wheel"; nothing consumes it yet.
    #
    # Only apps that actually pinned a wheel are tagged: titiler has no
    # hastegeo line, and an empty value would clobber a correct tag on a
    # component-scoped deploy that skipped wheel resolution.
    local EXTRA_TAGS=""
    if [ -n "$PINNED_HASTEGEO" ]; then
        EXTRA_TAGS="tags.hastegeo_version=${PINNED_HASTEGEO}"
    fi
    if [ -n "$PACKAGE_SHA256" ]; then
        EXTRA_TAGS="${EXTRA_TAGS:+$EXTRA_TAGS }tags.function_package_sha256=${PACKAGE_SHA256}"
    fi

    echo "Setting tags for Function App $FUNCTION_NAME ..."
    az functionapp update --name "$FUNCTION_NAME" --resource-group "$RESOURCE_GROUP" --set $AZ_FUNCTIONAPP_TAGS $EXTRA_TAGS
}

deploy_static_web_app() {
    # Get maps account client ID for managed identity auth
    echo "Retrieving maps account client ID..."
    MAPS_CLIENT_ID=$(az maps account show --name "$MAPS_ACCOUNT" --resource-group "$RESOURCE_GROUP" --query "properties.uniqueId" -o tsv) || {
        echo "ERROR: Failed to retrieve maps account client ID. Ensure service principal has appropriate permissions on maps account '$MAPS_ACCOUNT'." >&2
        exit 1
    }

    # Get function app master key with error handling
    echo "Retrieving function app master key..."
    FUNCTION_API_MASTER_KEY=$(az functionapp keys list --name "$FUNCTION_API" --resource-group "$RESOURCE_GROUP" --query "masterKey" -o tsv) || {
        echo "ERROR: Failed to retrieve function app master key. Ensure service principal has appropriate permissions on function app '$FUNCTION_API'." >&2
        exit 1
    }

    # Get static web app URL with error handling
    echo "Retrieving static web app URL..."
    STATIC_WEB_APP_URL=$(az staticwebapp show --name "$STATIC_WEB_APP" --resource-group "$RESOURCE_GROUP" --query "defaultHostname" -o tsv | sed 's|^|https://|') || {
        echo "ERROR: Failed to retrieve static web app URL. Ensure service principal has read permissions on static web app '$STATIC_WEB_APP'." >&2
        exit 1
    }

    cd "$(dirname "$0")/../../ui"

    cat <<EOF > .env
VITE_APP_MASTER_KEY=$FUNCTION_API_MASTER_KEY
VITE_AZURE_MAPS_CLIENT_ID=$MAPS_CLIENT_ID
VITE_API_URL=/api/haste/
VITE_STORAGE_APIM_URL=/api/haste/storage/get-artifacts
VITE_PROJECT_STORAGE_APIM_URL=/api/haste/storage/get-project-artifacts
VITE_REDIRECT_URI=$STATIC_WEB_APP_URL
VITE_AZURE_SUBSCRIPTION_ID=$SUBSCRIPTION_ID
VITE_AZURE_TENANT_ID=$TENANT_ID
VITE_SHOW_FOOTER=${VITE_SHOW_FOOTER:-false}
EOF

    npm install vite --save-dev
    swa build --auto

    swa deploy --app-location ./dist \
        --app-name "$STATIC_WEB_APP" \
        --tenant-id "$TENANT_ID" \
        --subscription-id "$SUBSCRIPTION_ID" \
        --env Production \
        --deployment-token "$(az staticwebapp secrets list --name "$STATIC_WEB_APP" --resource-group "$RESOURCE_GROUP" --query "properties.apiKey" -o tsv)"

    echo "Setting tags for Static Web App $STATIC_WEB_APP ..."
    az staticwebapp update --name "$STATIC_WEB_APP" --resource-group "$RESOURCE_GROUP" --tags $AZ_RESOURCE_TAGS

}

# Detect the HTTP endpoints currently exposed by a deployed Function App and
# create a matching APIM operation (plus a set-backend-service policy) for any
# that don't already exist. Existing operations are left untouched, so this only
# ever *adds* newly introduced endpoints - making it safe to run on every deploy.
#
# The APIM service and the base API (whose api-id matches the function app name)
# are provisioned by setup/setup_infra.sh. If either is missing we warn and skip
# rather than fail, so a code-only deploy to an environment without APIM still
# succeeds.
sync_apim_operations() {
    local FUNCTION_NAME=$1

    echo "+--------------------------------------------------+"
    echo "Syncing APIM operations for function app: $FUNCTION_NAME"
    echo "+--------------------------------------------------+"

    # The APIM service must exist before we can add operations to it.
    if ! az apim show --name "$API_MANAGEMENT" --resource-group "$RESOURCE_GROUP" > /dev/null 2>&1; then
        echo "⚠️  WARNING: API Management service '$API_MANAGEMENT' not found in '$RESOURCE_GROUP'. Skipping APIM operation sync."
        echo "   Provision APIM and the base API via setup/setup_infra.sh before syncing operations."
        return 0
    fi

    # The base API (api-id == function app name) must already be imported into
    # APIM; new endpoints can only be added to an existing API.
    if ! az apim api show --resource-group "$RESOURCE_GROUP" --service-name "$API_MANAGEMENT" --api-id "$FUNCTION_NAME" > /dev/null 2>&1; then
        echo "⚠️  WARNING: APIM API '$FUNCTION_NAME' not found in '$API_MANAGEMENT'. Skipping APIM operation sync."
        echo "   The base API is created by setup/setup_infra.sh; run it once before relying on incremental endpoint sync."
        return 0
    fi

    # Enumerate the function app's endpoints from Azure.
    local FUNCTION_OPERATIONS
    FUNCTION_OPERATIONS=$(az functionapp function list --name "$FUNCTION_NAME" --resource-group "$RESOURCE_GROUP" -o json) || {
        echo "⚠️  WARNING: Failed to list functions for '$FUNCTION_NAME'. Skipping APIM operation sync."
        return 0
    }

    while read -r OPERATION; do
        local OPERATION_NAME OPERATION_METHOD OPERATION_ROUTE TEMPLATE_PARAMETERS
        OPERATION_NAME=$(echo "$OPERATION" | jq -r '.config.name // (.id | split("/")[-1])')
        OPERATION_METHOD=$(echo "$OPERATION" | jq -r '.config.bindings[0].methods[0] // empty')
        OPERATION_ROUTE=$(echo "$OPERATION" | jq -r '.config.bindings[0].route // .config.name')

        # Skip non-HTTP triggers (queue/timer/blob triggers have no HTTP method).
        if [ -z "$OPERATION_METHOD" ] || [ "$OPERATION_METHOD" = "null" ]; then
            echo "Skipping '$OPERATION_NAME' (no HTTP method - not an HTTP endpoint)."
            continue
        fi

        echo "Processing endpoint: $OPERATION_NAME [method: $OPERATION_METHOD, route: $OPERATION_ROUTE]"

        # Translate route template parameters (e.g. options/{*path}) into the
        # named template parameter APIM expects.
        TEMPLATE_PARAMETERS=""
        case "$OPERATION_ROUTE" in
            *"{"*"}"*)
                OPERATION_ROUTE=$(echo "$OPERATION_ROUTE" | sed 's/\*//g')
                # Extract just the placeholder name from inside the braces so the
                # declared parameter matches the {param} in the url-template
                # (e.g. options/{*path} -> url-template options/{path}, param "path").
                OPERATION_ROUTE_PARAM=$(echo "$OPERATION_ROUTE" | sed -n 's/.*{\([^}]*\)}.*/\1/p')
                TEMPLATE_PARAMETERS="name=$OPERATION_ROUTE_PARAM required=true type=string"
                echo "  template parameter detected -> $OPERATION_ROUTE_PARAM"
                ;;
        esac

        # Only create operations that don't already exist - this is the "new
        # endpoint detection" step.
        if az apim api operation show \
            --resource-group "$RESOURCE_GROUP" \
            --service-name "$API_MANAGEMENT" \
            --api-id "$FUNCTION_NAME" \
            --operation-id "$OPERATION_NAME" > /dev/null 2>&1; then
            echo "  operation '$OPERATION_NAME' already exists in APIM. Skipping."
            continue
        fi

        echo "  creating new APIM operation '$OPERATION_NAME'..."
        # shellcheck disable=SC2046
        az apim api operation create \
            --resource-group "$RESOURCE_GROUP" \
            --service-name "$API_MANAGEMENT" \
            --api-id "$FUNCTION_NAME" \
            --operation-id "$OPERATION_NAME" \
            --display-name "$OPERATION_NAME" \
            --method "$(echo "$OPERATION_METHOD" | tr '[:lower:]' '[:upper:]')" \
            --url-template "/$OPERATION_ROUTE" \
            $( [ -n "$TEMPLATE_PARAMETERS" ] && echo "--template-parameters $TEMPLATE_PARAMETERS" ) || {
            echo "⚠️  WARNING: Failed to create operation '$OPERATION_NAME'. Continuing with remaining endpoints."
            continue
        }

        # Route the new operation to the function app backend via policy.
        local BICEP_TEMPLATE BICEP_TEMPLATE_FILE
        BICEP_TEMPLATE=$(cat <<EOF
resource operationPolicy 'Microsoft.ApiManagement/service/apis/operations/policies@2024-06-01-preview' = {
  name: '$API_MANAGEMENT/$FUNCTION_NAME/$OPERATION_NAME/policy'
  properties: {
    value: '''
<policies>
  <inbound>
    <base />
    <set-backend-service id="apim-generated-policy" backend-id="$FUNCTION_NAME" />
  </inbound>
  <backend>
    <base />
  </backend>
  <outbound>
    <base />
  </outbound>
  <on-error>
    <base />
  </on-error>
</policies>
'''
    format: 'xml'
  }
}
EOF
        )
        BICEP_TEMPLATE_FILE=$(mktemp).bicep
        echo "$BICEP_TEMPLATE" > "$BICEP_TEMPLATE_FILE"
        if az deployment group create --resource-group "$RESOURCE_GROUP" --template-file "$BICEP_TEMPLATE_FILE"; then
            echo "✅ Operation '$OPERATION_NAME' added to APIM and routed to '$FUNCTION_NAME'."
        else
            echo "⚠️  WARNING: Failed to set backend policy for '$OPERATION_NAME'."
        fi
        rm -f "$BICEP_TEMPLATE_FILE"
    done < <(echo "$FUNCTION_OPERATIONS" | jq -c '.[]')

    echo "APIM operation sync complete for '$FUNCTION_NAME'."
}

echo "Deploying component: $COMPONENT"

trap cleanup_deploy_access EXIT

# TiTiler takes the network baseline (fourth argument): only APIM may call it.
case "$COMPONENT" in
    all)
        deploy_function "$FUNCTION_API" "$(dirname "$0")/../../api/hastefuncapi" true
        sync_apim_operations "$FUNCTION_API"
        deploy_function "$FUNCTION_TITILER_API" "$(dirname "$0")/../../api/titilerfuncapi" false true
        deploy_function "$FUNCTION_QUEUE_API" "$(dirname "$0")/../../api/hastefuncqueues" true
        deploy_static_web_app
        ;;
    funcapi)
        deploy_function "$FUNCTION_API" "$(dirname "$0")/../../api/hastefuncapi" true
        sync_apim_operations "$FUNCTION_API"
        ;;
    funcqueue)
        deploy_function "$FUNCTION_QUEUE_API" "$(dirname "$0")/../../api/hastefuncqueues" true
        ;;
    titiler)
        deploy_function "$FUNCTION_TITILER_API" "$(dirname "$0")/../../api/titilerfuncapi" false true
        ;;
    swa)
        deploy_static_web_app
        ;;
    *)
        echo "ERROR: Unknown component '$COMPONENT'. Must be one of: all, funcapi, funcqueue, titiler, swa." >&2
        exit 1
        ;;
esac

echo "+--------------------------------------------------+"
echo "Deployment completed successfully."
echo "+--------------------------------------------------+"
