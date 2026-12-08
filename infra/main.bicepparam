using './main.bicep'

// Values are sourced from the azd environment (azd sets these as environment
// variables from `azd env set ...`). Defaults keep `az bicep build` / local
// what-if runs working without azd.

param resourcePrefix = readEnvironmentVariable('HASTE_RESOURCE_PREFIX', 'haste')
param location = readEnvironmentVariable('AZURE_LOCATION', 'westus2')
param randomSuffix = readEnvironmentVariable('HASTE_RANDOM_SUFFIX', 'dev1')

param apimPublisherEmail = readEnvironmentVariable('HASTE_APIM_PUBLISHER_EMAIL', '')
param apimPublisherName = readEnvironmentVariable('HASTE_APIM_PUBLISHER_NAME', 'AI For Good Lab')

// Shared / BYO resources.
param sharedResourceGroup = readEnvironmentVariable('HASTE_SHARED_RESOURCE_GROUP', '')
param sharedAcrName = readEnvironmentVariable('HASTE_SHARED_ACR_NAME', '')

// Batch (dual create-vs-BYO).
param batchAccountMode = readEnvironmentVariable('HASTE_BATCH_ACCOUNT_MODE', 'Create')
param existingBatchAccountName = readEnvironmentVariable('HASTE_EXISTING_BATCH_ACCOUNT', '')
param batchPoolMode = readEnvironmentVariable('HASTE_BATCH_POOL_MODE', 'Create')
param existingBatchPoolId = readEnvironmentVariable('HASTE_EXISTING_BATCH_POOL_ID', '')

// Batch container images (tag included) — feed the pool AND the api/queues app
// settings, so they must match the image the (immutable) Batch pool was created
// with. Override per env via HASTE_TRAINING_IMAGE / HASTE_IMAGERYPREP_IMAGE;
// bumping the tag requires recreating the pool (deploymentConfiguration is immutable).
param trainingImage = readEnvironmentVariable('HASTE_TRAINING_IMAGE', 'hastetraining:1.4.1')
param imageryprepImage = readEnvironmentVariable('HASTE_IMAGERYPREP_IMAGE', 'hasteimageryprep:1.4.1')

// Email sender domain.
param emailSenderDomainType = readEnvironmentVariable('HASTE_EMAIL_SENDER_DOMAIN_TYPE', 'AzureManaged')
param emailCustomDomain = readEnvironmentVariable('HASTE_EMAIL_CUSTOM_DOMAIN', '')

// Front Door (default off).
param enableFrontDoor = bool(readEnvironmentVariable('HASTE_ENABLE_FRONT_DOOR', 'false'))

// Dev-only auto-provisioning + anonymous auth (never true for production).
param developmentMode = bool(readEnvironmentVariable('HASTE_DEVELOPMENT_MODE', 'false'))

// Log Analytics retention (30-730 days). Lowering it deletes older data.
param logRetentionInDays = int(readEnvironmentVariable('HASTE_LOG_RETENTION_DAYS', '30'))

// v2.1.0 capacity-aware routing + per-job SAS (default = legacy single-pool).
param trainingPoolIds = readEnvironmentVariable('HASTE_BATCH_TRAINING_POOL_IDS', '')
param inferencePoolIds = readEnvironmentVariable('HASTE_BATCH_INFERENCE_POOL_IDS', '')
param imageryprepPoolIds = readEnvironmentVariable('HASTE_BATCH_IMAGERYPREP_POOL_IDS', '')
param useSas = bool(readEnvironmentVariable('HASTE_BATCH_USE_SAS', 'false'))
param managePools = bool(readEnvironmentVariable('HASTE_BATCH_MANAGE_POOLS', 'true'))

var uploadLimit = trim(readEnvironmentVariable('HASTE_MAX_UPLOAD_BYTES', ''))
var downloadLimit = trim(readEnvironmentVariable('HASTE_MAX_IMAGERY_DOWNLOAD_BYTES', ''))
var assessmentLimit = trim(readEnvironmentVariable('PUBLISH_ASSESSMENT_MAX_TOTAL_BYTES', ''))
param maxUploadBytes = int(empty(uploadLimit) ? '5368709120' : uploadLimit)
param maxImageryDownloadBytes = int(empty(downloadLimit) ? '8589934592' : downloadLimit)
param publishAssessmentMaxTotalBytes = int(empty(assessmentLimit) ? '536870912' : assessmentLimit)

// Data publishing feature flag (Local target). On by default; override with
// HASTE_PUBLISHING_ENABLED=false to disable.
param publishingEnabled = bool(readEnvironmentVariable('HASTE_PUBLISHING_ENABLED', 'true'))

// Planetary Computer publishing target. Provisioned/owned by the operator; the
// GeoCatalog is external to this template. Default off / unset.
param pcProviderEnabled = bool(readEnvironmentVariable('HASTE_PC_PROVIDER_ENABLED', 'false'))
param publishExplorerRenderEnabled = bool(readEnvironmentVariable('HASTE_PUBLISH_EXPLORER_RENDER_ENABLED', 'true'))
param pcGeocatalogUrl = readEnvironmentVariable('HASTE_PC_GEOCATALOG_URL', '')
param pcExplorerUrl = readEnvironmentVariable('HASTE_PC_EXPLORER_URL', '')
param pcIngestionSource = readEnvironmentVariable('HASTE_PC_INGESTION_SOURCE', '')
param pcCollectionPrefix = readEnvironmentVariable('HASTE_PC_COLLECTION_PREFIX', 'haste-')
param pcPublishingLicense = readEnvironmentVariable('HASTE_PC_PUBLISHING_LICENSE', 'CC-BY-4.0')
// STAC processor attribution (the organization operating this deployment).
param publishingOrganizationName = readEnvironmentVariable('HASTE_PUBLISHING_ORGANIZATION_NAME', '')
param publishingOrganizationUrl = readEnvironmentVariable('HASTE_PUBLISHING_ORGANIZATION_URL', '')
param publishStorageAccountUrl = readEnvironmentVariable('HASTE_PUBLISH_STORAGE_ACCOUNT_URL', '')
param publishBlobContainer = readEnvironmentVariable('HASTE_PUBLISH_BLOB_CONTAINER', '')
param pcGeoCatalogIngestPrincipalId = readEnvironmentVariable('HASTE_PC_GEOCATALOG_INGEST_PRINCIPAL_ID', '')

// Shared hub batch-subnet the multi-tenant pools live in; this env's storage
// allowlists it so those pools can reach its blobs. Empty for single-tenant prod.
param sharedBatchSubnetId = readEnvironmentVariable('HASTE_SHARED_BATCH_SUBNET_ID', '')

// Persist these per environment only after each corresponding cutover gate.
param keylessAppCutover = bool(readEnvironmentVariable('HASTE_KEYLESS_APP_CUTOVER', 'false'))
param allowMainSharedKeyAccess = bool(readEnvironmentVariable('HASTE_ALLOW_MAIN_SHARED_KEY_ACCESS', 'true'))
param allowFileSharedKeyAccess = bool(readEnvironmentVariable('HASTE_ALLOW_FILE_SHARED_KEY_ACCESS', 'true'))
