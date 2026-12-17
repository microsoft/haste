# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.

import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]


class ReleaseWorkflowPolicyTests(unittest.TestCase):
    def test_external_actions_are_pinned_to_full_sha(self):
        workflows = [
            ".github/workflows/hastegeo-build.yml",
            ".github/workflows/hastegeo-publish.yml",
            ".github/workflows/deploy-apps.yml",
            ".github/workflows/docker-build-and-push.yml",
            ".github/workflows/dependency-validation.yml",
            ".github/workflows/rc-cleanup.yml",
            ".github/workflows/release.yml",
        ]

        failures = []
        for relative_path in workflows:
            path = REPO_ROOT / relative_path
            for line_number, line in enumerate(
                path.read_text(encoding="utf-8").splitlines(),
                start=1,
            ):
                if "uses:" not in line:
                    continue
                reference = line.split("uses:", 1)[1].strip().split()[0]
                if reference.startswith("./"):
                    continue
                if not re.search(r"@[0-9a-f]{40}$", reference):
                    failures.append(
                        f"{relative_path}:{line_number}: {reference}"
                    )

        self.assertEqual([], failures)

    def test_action_shas_match_their_repositories(self):
        expected = {
            "actions/setup-node": "8fccf151e3ba8038c300f83b40c8fd1e94f9c5ce",  # pragma: allowlist secret
            "azure/login": "1384c340ab2dda50fed2bee3041d1d87018aa5e8",  # pragma: allowlist secret
        }
        workflows = [
            ".github/workflows/hastegeo-build.yml",
            ".github/workflows/hastegeo-publish.yml",
            ".github/workflows/deploy-apps.yml",
            ".github/workflows/docker-build-and-push.yml",
        ]

        failures = []
        for relative_path in workflows:
            text = (REPO_ROOT / relative_path).read_text(encoding="utf-8")
            for action, sha in expected.items():
                for reference in re.findall(
                    rf"{re.escape(action)}@([0-9a-f]{{40}})", text
                ):
                    if reference != sha:
                        failures.append(
                            f"{relative_path}: {action}@{reference}"
                        )

        self.assertEqual([], failures)

    def test_pr_build_job_has_no_write_credentials(self):
        workflow = (
            REPO_ROOT / ".github/workflows/hastegeo-build.yml"
        ).read_text(encoding="utf-8")

        self.assertIn("contents: read", workflow)
        self.assertIn("persist-credentials: false", workflow)
        self.assertNotIn("contents: write", workflow)
        self.assertNotIn("id-token: write", workflow)

    def test_privileged_publisher_is_default_branch_workflow_run(self):
        workflow = (
            REPO_ROOT / ".github/workflows/hastegeo-publish.yml"
        ).read_text(encoding="utf-8")

        self.assertIn("workflow_run:", workflow)
        self.assertIn(
            "ref: ${{ github.event.repository.default_branch }}",
            workflow,
        )
        self.assertNotIn("pull_request:", workflow)
        self.assertIn(
            "github.event.workflow_run.head_repository.full_name",
            workflow,
        )
        self.assertIn("PR head changed after the wheel build", workflow)
        self.assertIn("PR #$PR_NUMBER is not open", workflow)

    def test_rc_and_stable_are_both_automatic_but_kill_switched(self):
        workflow = (
            REPO_ROOT / ".github/workflows/hastegeo-publish.yml"
        ).read_text(encoding="utf-8")
        publisher = (
            REPO_ROOT / ".github/scripts/publish_hastegeo_wheel.py"
        ).read_text(encoding="utf-8")
        self.assertIn("workflow_run:", workflow)
        rc_block = workflow.split("  publish-rc:", 1)[1].split(
            "  publish-stable:", 1
        )[0]
        stable_block = workflow.split("  publish-stable:", 1)[1].split(
            "  build-rc-images:", 1
        )[0]
        self.assertNotIn("environment:", rc_block)
        self.assertIn("HASTEGEO_RC_PUBLISH_ENABLED", rc_block)
        # Merging to the default branch is the release approval, so stable
        # publication carries no protected environment.
        # HASTEGEO_PUBLISH_ENABLED stays as the kill switch.
        self.assertNotIn("environment:", stable_block)
        self.assertIn("HASTEGEO_PUBLISH_ENABLED", stable_block)
        self.assertNotIn("HASTEGEO_RELEASE_APPROVAL_CONFIGURED", stable_block)
        self.assertIn("contents: write", workflow)
        self.assertNotIn("--clobber", publisher)

    def test_publish_workflow_runs_are_serialized(self):
        """Concurrent runs must not race for the same "next" RC number.

        "prepare" re-resolves the version independently of the triggering
        build. If two builds for different commits both find the release
        with no RC yet for their target version, they both compute the
        same next number, and whichever publishes second permanently fails
        because its already-uploaded build artifact can never match a
        re-resolved, higher RC number. A workflow-level concurrency group
        (not just the publish-rc job's) prevents this by ensuring only one
        run's "prepare" step is ever resolving a version against the
        release state at a time.
        """
        workflow = (
            REPO_ROOT / ".github/workflows/hastegeo-publish.yml"
        ).read_text(encoding="utf-8")
        pre_jobs = workflow.split("\njobs:", 1)[0]

        self.assertIn("concurrency:", pre_jobs)
        self.assertIn("group: hastegeo-publish", pre_jobs)
        self.assertIn("cancel-in-progress: false", pre_jobs)

    def test_pr_workflow_does_not_build_images_twice(self):
        workflow = (
            REPO_ROOT / ".github/workflows/hastegeo-build.yml"
        ).read_text(encoding="utf-8")
        self.assertNotIn("validate-images:", workflow)
        self.assertNotIn("docker build", workflow)

    def test_rc_images_use_exact_matching_wheel_version(self):
        workflow = (
            REPO_ROOT / ".github/workflows/hastegeo-publish.yml"
        ).read_text(encoding="utf-8")
        image_block = workflow.split("  build-rc-images:", 1)[1].split(
            "  rc-artifact-summary:", 1
        )[0]

        self.assertIn(
            "Stamp RC version into image source",
            image_block,
        )
        self.assertIn('IMAGE_REF="${IMAGE_NAME}:${VERSION}"', image_block)
        self.assertNotIn("TAG_PREFIX", image_block)
        self.assertIn("Reusing already locked RC image", image_block)

    def test_scheduled_cleanup_is_report_only(self):
        workflow = (REPO_ROOT / ".github/workflows/rc-cleanup.yml").read_text(
            encoding="utf-8"
        )
        report_block = workflow.split("  report:", 1)[1].split("  delete:", 1)[
            0
        ]
        delete_block = workflow.split("  delete:", 1)[1]

        self.assertNotIn("--apply", report_block)
        self.assertIn("environment: hastegeo-release", delete_block)
        self.assertIn("--apply", delete_block)

    def test_function_publish_failure_is_not_swallowed(self):
        deploy_script = (
            REPO_ROOT / ".github/scripts/deploy_apps.sh"
        ).read_text(encoding="utf-8")

        self.assertNotIn(
            "Function deployment completed but health check failed",
            deploy_script,
        )
        self.assertIn("func azure functionapp publish", deploy_script)

    def test_deploy_runner_is_pinned_for_the_microsoft_apt_repository(self):
        workflow = (REPO_ROOT / ".github/workflows/deploy-apps.yml").read_text(
            encoding="utf-8"
        )

        self.assertIn("runs-on: ubuntu-24.04", workflow)
        self.assertNotIn("runs-on: ubuntu-latest", workflow)

    def test_feature_runtime_build_attests_without_publishing(self):
        workflow = (
            REPO_ROOT / ".github/workflows/gdal-runtime-build.yml"
        ).read_text(encoding="utf-8")
        attest = workflow.split("  attest:", 1)[1].split(
            "  publisher-unit:", 1
        )[0]
        publish = workflow.split("  publish:", 1)[1]

        self.assertEqual(1, workflow.count("  workflow_dispatch:"))
        self.assertIn("github.event_name == 'workflow_dispatch'", attest)
        self.assertIn("github.ref != 'refs/heads/main'", attest)
        self.assertIn("!inputs.candidate_dev1", attest)
        self.assertIn("github.event_name == 'push'", publish)
        self.assertIn("github.ref == 'refs/heads/main'", publish)

    def test_feature_branch_deploys_are_attested_and_dev_only(self):
        workflow = (REPO_ROOT / ".github/workflows/deploy-apps.yml").read_text(
            encoding="utf-8"
        )
        packages = workflow.split(
            "      - name: Download tested Function App packages", 1
        )[1].split("      - name: Setup Node.js", 1)[0]
        guard = workflow.split("      - name: Validate deployment source", 1)[
            1
        ].split("      - name: Download tested Function App packages", 1)[0]
        self.assertIn("validate_function_package_run.py", guard)
        self.assertIn("--check-source-only", guard)
        self.assertIn("validate_function_package_run.py", packages)
        self.assertIn('--source-ref "$GITHUB_REF"', packages)
        self.assertIn('--source-digest "$EXPECTED_SHA"', packages)
        self.assertNotIn("--source-ref refs/heads/main", packages)
        self.assertNotIn("Require an approved pull request", workflow)

    def test_existing_docker_workflow_skips_hastelib_changes(self):
        workflow = (
            REPO_ROOT / ".github/workflows/docker-build-and-push.yml"
        ).read_text(encoding="utf-8")

        self.assertIn("'hastelib/**'", workflow)
        self.assertIn(
            'HASTELIB_CHANGED="${{ needs.detect-changes.outputs.hastelib }}"',
            workflow,
        )
        self.assertIn('"$HASTELIB_CHANGED" != "true"', workflow)
        self.assertIn("Build and Push Docker Image", workflow)

    def test_rc_deploy_defaults_all_artifacts_to_same_version(self):
        """An RC ships wheel and images as one locked set, so a blank image
        tag means the wheel version and a mismatch is refused. Only RC
        defaults this way: other channels inherit the deployed image instead
        (see test_blank_image_tag_inherits_the_deployed_image)."""
        workflow = (REPO_ROOT / ".github/workflows/deploy-apps.yml").read_text(
            encoding="utf-8"
        )

        self.assertIn('if [[ "$VERSION" == *rc* ]]; then', workflow)
        self.assertIn('TRAINING_TAG="${TRAINING_TAG:-$VERSION}"', workflow)
        self.assertIn('IMAGEPREP_TAG="${IMAGEPREP_TAG:-$VERSION}"', workflow)
        self.assertIn(
            "RC deployments require matching wheel and image tags",
            workflow,
        )

    def test_blank_image_tag_inherits_the_deployed_image(self):
        """A branch touching neither hastelib/ nor docker/ builds no images,
        and there is no stable image build on merge, so the old default (the
        resolved wheel version) named a tag that did not exist. Blank must
        mean 'keep what is running', not 'guess'."""
        workflow = (REPO_ROOT / ".github/workflows/deploy-apps.yml").read_text(
            encoding="utf-8"
        )

        self.assertIn("AZURE_BATCH_DOCKER_IMAGE", workflow)
        self.assertIn("AZURE_BATCH_IMAGERYPREP_DOCKER_IMAGE", workflow)
        self.assertIn(
            'TRAINING_TAG="${TRAINING_TAG:-$(read_tag '
            'AZURE_BATCH_DOCKER_IMAGE)}"',
            workflow,
        )
        # Inheriting needs credentials, so it must follow Azure Login.
        self.assertLess(
            workflow.index("Azure Login"),
            workflow.index("Resolve matching image tags"),
            "image-tag resolution must run after Azure Login",
        )
        # funcapi and funcqueue each hold their own copy of the setting and
        # can drift, so the tag must be read from the app being deployed --
        # reading the wrong one silently moves an app onto the other's image.
        self.assertIn('if [[ "$COMPONENT" == "funcapi" ]]; then', workflow)
        self.assertIn('SOURCE_APP="$API_APP"', workflow)
        self.assertIn('SOURCE_APP="$QUEUE_APP"', workflow)
        self.assertIn('--name "$SOURCE_APP"', workflow)
        # A first deploy has nothing to inherit and must say so, not guess.
        self.assertIn("No image tag given and none to inherit", workflow)

    def test_deployed_wheel_version_is_recorded_as_a_tag(self):
        """Nothing on a function app says which hastegeo it runs -- the wheel
        is pinned into requirements.txt and forgotten -- so a blank
        hastegeo_version silently moves an app to latest stable. This tag is
        the record; the read-back that would consume it is future work."""
        script = (REPO_ROOT / ".github/scripts/deploy_apps.sh").read_text(
            encoding="utf-8"
        )
        workflow = (REPO_ROOT / ".github/workflows/deploy-apps.yml").read_text(
            encoding="utf-8"
        )

        self.assertIn(
            "HASTEGEO_VERSION: ${{ steps.hastegeo.outputs.version }}", workflow
        )
        self.assertIn(
            'EXTRA_TAGS="tags.hastegeo_version=${PINNED_HASTEGEO}"', script
        )
        # Only apps that actually pinned a wheel: an empty value would clobber
        # a correct tag, and titiler never installs hastegeo at all.
        self.assertIn('PINNED_HASTEGEO="${HASTEGEO_VERSION:-}"', script)
        self.assertIn('if [ -n "$PINNED_HASTEGEO" ]; then', script)
        self.assertIn("--set $AZ_FUNCTIONAPP_TAGS $EXTRA_TAGS", script)

    def test_component_options_are_bare_values(self):
        """A choice option is the literal value passed to deploy_apps.sh,
        which rejects anything outside its case list -- so a decorated label
        like 'funcapi (API backend)' would break every non-all deploy."""
        workflow = (REPO_ROOT / ".github/workflows/deploy-apps.yml").read_text(
            encoding="utf-8"
        )
        script = (REPO_ROOT / ".github/scripts/deploy_apps.sh").read_text(
            encoding="utf-8"
        )

        # Parsed as text, not with PyYAML: the build-wheel job installs only
        # the pinned build frontend, so this suite must stay dependency-free.
        block = workflow.split("\n      component:", 1)[1]
        block = re.split(r"\n      \w+:", block, maxsplit=1)[0]
        options = re.findall(r"^\s+- (.+?)\s*$", block, re.MULTILINE)

        self.assertEqual(
            ["all", "funcapi", "funcqueue", "titiler", "swa"],
            options,
            "component options changed; deploy_apps.sh must accept each one",
        )
        for option in options:
            self.assertRegex(option, r"^[a-z]+$", f"{option!r} is not bare")
            self.assertIn(f"    {option})", script)

    @staticmethod
    def _top_level_block(content, key):
        """Text under a top-level azure.yaml key, up to the next top-level key."""
        marker = "\n{}:".format(key)
        if marker not in content:
            return ""
        lines = []
        for line in content.split(marker, 1)[1].splitlines():
            if line and not line[0].isspace() and not line.startswith("#"):
                break
            lines.append(line)
        return "\n".join(lines)

    @staticmethod
    def _service_block(services_block, name):
        """Text under one service entry (2-space indent), up to the next one."""
        marker = "\n  {}:".format(name)
        if marker not in services_block:
            return ""
        lines = []
        for line in services_block.split(marker, 1)[1].splitlines():
            if line.strip() and not line.startswith("    "):
                break
            lines.append(line)
        return "\n".join(lines)

    def test_hastegeo_pin_hooks_are_service_scoped(self):
        """The hastegeo pin/unpin hooks must be per service, never root-level.

        azd fires root-level hooks around the matching *command*, so a root
        `prepackage` runs for `azd package` but is skipped by `azd deploy`'s
        internal packaging step. The package then ships the unresolvable
        `-e ../../hastelib` line and the Oryx build fails with "not a valid
        editable requirement". The two placements look identical in review and
        only diverge at deploy time, so pin the invariant here.

        Parsed with stdlib only: this suite runs in CI via `unittest discover`
        on a runner that installs nothing but the build frontend.
        """
        content = (REPO_ROOT / "azure.yaml").read_text(encoding="utf-8")

        root_hooks = self._top_level_block(content, "hooks")
        self.assertIn("preprovision", root_hooks, "root hooks block not found")
        for hook in ("prepackage", "postpackage"):
            self.assertNotIn(
                hook,
                root_hooks,
                "'{}' must not be a root hook -- azd deploy skips it, "
                "shipping an unresolvable editable requirement.".format(hook),
            )

        # titiler has no hastegeo dependency and deliberately has neither hook.
        services = self._top_level_block(content, "services")
        for service in ("api", "queues"):
            block = self._service_block(services, service)
            self.assertTrue(block, "service '{}' not found".format(service))
            self.assertIn("prepackage", block, service + " lost its pin hook")
            self.assertIn(
                "postpackage", block, service + " lost its unpin hook"
            )
            # Service hooks run with the service directory as cwd, so the paths
            # must climb back to the repo root.
            self.assertIn("../../deploy/pin-hastegeo-wheel.ps1", block)
            self.assertIn("../../deploy/unpin-hastegeo-wheel.ps1", block)
            # A failed pin must fail the deploy: an unpinned package "succeeds"
            # and only breaks at task runtime.
            pin = block.split("prepackage:", 1)[1].split("postpackage:", 1)[0]
            self.assertIn("continueOnError: false", pin)


class ReleaseBodyShapeTests(unittest.TestCase):
    """A release page carries what a reader must act on, and links out."""

    def setUp(self):
        self.workflow = (
            REPO_ROOT / ".github/workflows/release.yml"
        ).read_text(encoding="utf-8")

    def test_notes_are_summarised_not_reproduced_in_full(self):
        self.assertIn("--summary", self.workflow)

    def test_release_name_is_the_bare_version(self):
        # The changelog heading keeps its descriptive title, since the anchor
        # is built from it; the releases page stays a clean version list.
        self.assertIn('echo "title=$TAG"', self.workflow)
        self.assertNotIn("--print-title", self.workflow)

    def test_body_links_to_the_changelog_anchor(self):
        self.assertIn("--print-anchor", self.workflow)
        self.assertIn("CHANGELOG.md#$ANCHOR", self.workflow)

    def test_the_link_precedes_the_artifacts_table(self):
        # Order in the published body follows step order, since each step
        # appends to release-notes.md.
        link = self.workflow.index("- name: Link to the full changelog entry")
        wheel = self.workflow.index(
            "- name: Resolve the matching hastegeo wheel"
        )
        publish = self.workflow.index("- name: Create or update the release")
        self.assertLess(link, wheel)
        self.assertLess(wheel, publish)


class WheelProvenanceTests(unittest.TestCase):
    """A release cites its hastegeo wheel; it never hosts a copy."""

    def setUp(self):
        self.workflow = (
            REPO_ROOT / ".github/workflows/release.yml"
        ).read_text(encoding="utf-8")

    def test_wheel_is_resolved_from_reachable_tags(self):
        self.assertIn("git tag --list 'hastegeo-v*' --merged", self.workflow)
        self.assertIn("sort -V", self.workflow)

    def test_a_missing_wheel_tag_is_not_an_error(self):
        # Releases predating wheel tagging must publish without a wheel
        # rather than failing or inventing one.
        self.assertIn("recording no wheel", self.workflow)

    def test_only_a_wheel_present_in_the_store_is_cited(self):
        self.assertIn("is not an asset on haste-binaries", self.workflow)

    def test_the_wheel_is_linked_and_never_copied(self):
        # haste-binaries is the registry: a wheel needs a stable URL when it
        # is built, long before a product tag exists. A copy on the release
        # would be a second URL for identical bytes that no pin references.
        self.assertIn("releases/download/haste-binaries/", self.workflow)
        self.assertNotIn("gh release upload", self.workflow)
        self.assertNotIn("gh release download", self.workflow)


class LatestBadgePolicyTests(unittest.TestCase):
    """The Latest badge must track the newest stable release, not the
    most recently published one."""

    def setUp(self):
        self.workflow = (
            REPO_ROOT / ".github/workflows/release.yml"
        ).read_text(encoding="utf-8")

    def test_latest_is_never_set_unconditionally(self):
        # A bare "--latest" would let a backfill or a notes re-publish of an
        # old tag steal the badge from a newer release.
        self.assertNotIn("(--latest)", self.workflow)
        self.assertIn("--latest=true", self.workflow)
        self.assertIn("--latest=false", self.workflow)

    def test_badge_is_reconciled_from_the_live_release_list(self):
        # Deciding from a checkout-time tag snapshot let a slow run write a
        # stale badge; the live list makes concurrent runs converge instead.
        self.assertIn("Reconcile the Latest badge", self.workflow)
        self.assertIn("gh release list", self.workflow)
        self.assertIn("sort -V", self.workflow)
        self.assertIn('gh release edit "$NEWEST"', self.workflow)

    def test_publish_step_never_claims_the_badge_itself(self):
        self.assertIn("FLAGS=(--latest=false)", self.workflow)

    def test_prereleases_and_drafts_are_excluded_from_the_badge(self):
        self.assertIn("--prerelease", self.workflow)
        self.assertIn(
            ".isPrerelease == false and .isDraft == false", self.workflow
        )

    def test_full_history_is_fetched_so_tags_are_visible(self):
        self.assertIn("fetch-depth: 0", self.workflow)

    def test_tooling_is_checked_out_from_the_default_branch(self):
        # Historical tags predate the extractor, so a backfill that checked
        # out the tag would have nothing to run.
        self.assertIn(
            "ref: ${{ github.event.repository.default_branch }}",
            self.workflow,
        )
        self.assertNotIn("ref: ${{ steps.tag.outputs.tag }}", self.workflow)

    def test_concurrency_group_is_scoped_per_tag(self):
        # A single shared group is a trap: GitHub keeps only one *pending* run
        # per group, so each new dispatch cancels the one queued behind it and
        # a backfill silently loses releases.
        self.assertIn(
            "group: product-release-${{ github.event.inputs.tag "
            "|| github.ref_name }}",
            self.workflow,
        )
        self.assertIn("cancel-in-progress: false", self.workflow)


if __name__ == "__main__":
    unittest.main()
