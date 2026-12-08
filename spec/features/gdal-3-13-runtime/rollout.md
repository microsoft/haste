# Rollout: GDAL 3.13 Native Runtime

## Order

1. The verified `3.13.3+haste.2` runtime and binding wheels are published
   immutably. The consumer-pin change updates all consumers and validates the
   pinned assets.
2. Before merge, manually build and attest the exact feature-branch packages,
   then deploy them to dev1 or dev2 through the normal workflow. Verify the
   APIs, tiles, imageryprep and training workflows. Feature-branch deployment
   is not available for production.
3. After merge, deploy to dev environments: Function Apps from
   build-once packages, then both Batch images. Collect the runtime report
   from every app and from one imagery preparation run and one
   training/inference run.
4. Run the UI smoke tests: tiles, labeling and results views.
5. Deploy to production only after the security reviewer approves the
   evidence.

## Rollback

- **Function Apps.** Redeploy the previous package by its recorded SHA-256.
- **Batch images.** Point the pools at the previous image digest.
- **Never relax configuration as a rollback.** A runtime that fails its
  self-check stays down until a correct artifact is deployed.

## Notes for contributors

Deploying a Function App from a branch without this change reinstalls the
old dependencies. Rebase before deploying once this lands.

## Security rebuild staging

For each security rebuild, keep consumers pinned to the last published runtime
while the candidate is built and reviewed. Switch only after security and
publication approval, and verify all immutable assets before updating consumer
pins. Deployment remains separately approved.

Do not treat an unreviewed scanner exception as a fix. If a finding cannot be
fixed or proven inapplicable with approved evidence, publication remains blocked.
