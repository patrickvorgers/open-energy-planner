# Joint release identity

The app and integration form one release. The user prepares a draft GitHub
release and explicitly runs its checked publication workflow. Its existing tag
determines the semantic version, for example `v0.3.0` becomes
`0.3.0`. The title and release notes do not determine the number. Tags may omit
the v prefix and may contain semantic prerelease identifiers. Tags with `+`
build metadata are rejected because HA uses the version as a Docker image tag.
The version after removing the optional v prefix must not exceed 128 characters.
CI never increments a release number automatically.

The tagged release build reads the draft release description and stores its
Markdown under the version heading in the app's `CHANGELOG.md`. Home Assistant
Supervisor reads that file from the published app repository when it displays
update details. Finish editing the release description before dispatching Release.
The changelog is part of the original checksummed bundle, so publication retries
retain the notes from that build. A tagged-release job reads the draft with the
repository permission GitHub requires for draft access and passes the metadata
from that attempt to the read-only build job. Development builds skip the lookup.

The Release workflow dispatches a separate Checks run for the selected tag.
Checks runs the full suite and stamps the
tag's version into both HA manifests and both packaged identity files without
editing repository sources. Packaging verifies that the tag identifies the
actual checked-out commit. A release-only job attaches the tested app repository,
integration ZIP, manifest and hashes to that existing GitHub release. It cannot
run for pull requests and does not replace existing release assets on retries.
The release tag must include both current workflow files. For an older release,
resume the original workflow run on its existing tag. Full checks run before distribution.
Assets remain in the draft until checks and app-channel publication succeed.
No deployment to HA is automatic.

## Prepare and publish a release

1. Create an immutable version tag on the intended verified commit on `main`.
      Push that tag without moving an existing tag. Prepare a GitHub **draft release**
for that existing tag with the tag as its title, its release notes and the
   intended prerelease flag. Marketplace shows the tag as the version heading and
   adds the release title only when it differs from the tag. A title equal to the
   tag keeps the version visible in GitHub's release list and shown once in Home
   Assistant. The publisher sets the title to the tag when it makes the draft
   public.
   Start the draft notes with the [standard installation section](#standard-release-notes).
2. Dispatch **Release** explicitly on that tag using an authenticated GitHub CLI:

   ```console
   gh workflow run release.yaml --ref v0.3.2
   ```

3. Open the **Release request** job summary and use its numeric Checks run ID
   with `gh run view <run-id> --web` to open the exact **Release Checks** run.
   A successful Release request records that GitHub accepted the dispatch.
   Checks owns validation, the matched installation bundle and publication.
   It verifies the tag and commit, then checks the original Release request
   against GitHub's run metadata for the same repository, workflow, tag and
   commit. A direct Checks dispatch with the draft release tag field empty
   runs validation only.

   - To resume a failed build or publication, open the original Checks run and
     rerun its failed jobs. Its original artifacts remain tied to that run.
   - To stop publication before it completes, cancel the original Checks run.
     Cancelling the Release request does not cancel the independently scheduled run.
   - A Release request dispatches only on its first attempt. If that attempt
     was canceled before dispatch, start a new Release request. If dispatch ran
     or its outcome is uncertain, check **Actions > Checks** for the original
     run before retrying.
4. The publisher attaches or verifies every original asset while the release is
   still a draft. For stable releases, it then publishes and verifies the app
   channel. Only afterward does it make the GitHub release public, allowing
   Marketplace to offer the integration. Notify users only after the complete
   publication job succeeds and both channels show the matching release.

Do not publish the GitHub release manually before running this procedure.
Publishing a release in the GitHub UI does not start the Release workflow. An app publication
failure leaves the integration asset in its draft rather than exposing a newer
integration with an old app. GitHub prereleases retain their flag and do not
advance the stable app channel, including when their tag is numeric.

Release requests and release Checks runs have independent concurrency groups
keyed by their GitHub run IDs. Two release tags on the same commit get separate
runs. The immutable tag binds the requested source commit, and ordinary validation
retains its own group. Publication jobs share a repository-wide concurrency
group with cancellation disabled. Different release tags cannot interleave their asset, app-channel and
final GitHub publication steps. The app channel's downgrade guard still rejects
an older version when a newer version has already been published.

The two stores do not provide a cross-store atomic transaction. The app channel
is updated before final GitHub release visibility. If that final API call fails,
the job fails and must be resumed before announcing the release. Users keep
paired updates under their own control rather than enabling independent automatic
updates. Existing version/build mismatch checks continue to refuse an unmatched
connection during an incomplete update.

### Standard release notes

Copy this section as the first section of each release description. Put the
release-specific changes below it.

````markdown
### Thank you for using Open Energy Planner. A ⭐ on GitHub is much appreciated!
---
# Open Energy Planner Installation

<details>
<summary>Update an existing installation</summary>
<br>

1. In Home Assistant, open *"Settings > Marketplace > Open Energy Planner"* and check the integration update. If the matching version is missing, open the repository menu and choose *"Refresh information"* as an administrator.
2. In *"Settings > Apps > Open Energy Planner"*, check the planner app update. Install both components from their respective channels at the same release version and build.
3. Restart Home Assistant to load the updated integration, then verify the app and integration are connected.

For administrator-managed installations, use the original update channel and a matched app and integration bundle.

[Installation update guide](https://patrickvorgers.github.io/open-energy-planner/docs/users/install/#updates-and-existing-installations)

</details>

<details>
<summary>New installation on Home Assistant OS</summary>
<br>

OEP needs two components: the **OEP planner app** and the **OEP integration**. The planner app supports Home Assistant OS on AMD64 and ARM64 from the same release. This app-store route uses the stable app channel and does not install prereleases. See the [full installation guide](https://patrickvorgers.github.io/open-energy-planner/docs/users/install/) for all requirements and other routes. Install and start the planner app first. Then install the integration and restart Home Assistant. The components connect automatically.

1. Open *"Settings > Apps"* and select *"Install app"*. Open the three-dot menu and select *"Repositories"*. Add this app repository:

   ```text
   https://github.com/patrickvorgers/open-energy-planner#ha-app-store
   ```

2. Open the *"Open Energy Planner"* repository section and select *"Open Energy Planner App"*. Select *"Install"* and wait for the image build to finish.
3. Open the installed app's *"Info"* tab. Turn on *"Start on boot"* and *"Show in sidebar"*. Keep *"Auto update"* off. Select *"Start"*.

   **Check:** the app shows it is running and *"Open Web UI"* is visible.

4. Open *"Settings > Marketplace > Add from link"*. Add this Marketplace repository:

   ```text
   https://github.com/patrickvorgers/open-energy-planner
   ```

5. Open *"Open Energy Planner Integration"*, select *"Install"* and confirm. Use the same release version as the app.

   **Check:** Marketplace shows the integration as installed.

6. Open *"Settings > System"* and select *"Restart Home Assistant"*. Leave the planner app running. Do not select *"Add integration"* for Open Energy Planner.

   **Check:** *"Settings > Devices & services"* shows one *"Open Energy Planner"* entry without a problem message.

7. Open the app from *"Open Web UI"* or from the *"Open Energy Planner"* sidebar entry.

If a form titled *"Advanced manual connection"* appears, select *"Cancel"*. Do not enter anything in *"App URL"* or *"Local API token"*. Confirm the app is running, check that the app and integration versions match, then restart Home Assistant again. That form is only for Home Assistant Container (Docker) and other standalone installations.

</details>

<details>
<summary>Install on Home Assistant Container (Docker)</summary>
<br>

Home Assistant Container has no Supervisor app store. The integration installs through Marketplace as usual. Run the planner as a Docker container and connect it with the *"Advanced manual connection"* form using *"App URL"* and *"Local API token"*.

The [Home Assistant Container (Docker)](https://patrickvorgers.github.io/open-energy-planner/docs/users/install/#home-assistant-container-docker) section gives the exact steps, the token command and the update steps.

</details>
````

## Marketplace and app-store publication

The built-in Home Assistant Marketplace reads the root `hacs.json` for the
selected release. It uses `zip_release` and `filename` to install
`open_energy_planner.zip` and checks `homeassistant` against the running Core
version. The app declares the same minimum in `ha_app/config.yaml`.
See the [Home Assistant 2026.11.0 Marketplace source][marketplace-source].
Marketplace installs the integration. The app store installs the planner app.
See the [installation guide](../users/install.md) for both routes.

The [Marketplace validation workflow][marketplace-validation] runs HACS
validation without ignored checks and runs Hassfest. For inclusion in the
default catalog, verify both jobs on the intended release commit before
publishing a new stable release. The catalog submission goes to
[hacs/default][marketplace-catalog] and links to the stable release and both
successful jobs. Users can add OEP from its GitHub link before catalog inclusion.

[marketplace-validation]: https://github.com/patrickvorgers/open-energy-planner/actions/workflows/marketplace-validation.yaml
[marketplace-catalog]: https://hacs.xyz/docs/publish/include/

The supported minimum is **Home Assistant Core 2026.11.0**. Full HA tests and
provisioning use the same pinned stable Core image and digest, currently
**2026.12.1**. Checks that select the real HA test lane also run the existing
HA contracts and connection tests on the exact minimum. Updating the stable
CI image leaves the production minimum in place. Raise the minimum when a
required Core or Marketplace API cannot be supported on the current minimum
and the scope change is approved. Update both installer declarations, the
minimum CI image and the installation documentation together, then verify the
new minimum and the current stable release.

[marketplace-source]: https://github.com/home-assistant/core/blob/2026.11.0/homeassistant/components/marketplace/repositories/base.py#L2020-L2055

After every draft asset has been uploaded or verified, `publish_release` publishes
stable releases to the `ha-app-store` branch in this same repository. Users add
`https://github.com/patrickvorgers/open-energy-planner#ha-app-store` to the
Supervisor app store. No extra repository, image registry or access credential
is required. Supervisor builds the original packaged Docker context locally.
Pre-releases keep their downloadable assets but never advance this stable channel.
Both GitHub's prerelease flag and semantic prerelease tags exclude publication.

The publisher checks the archive hash and matched app identity before writing.
It copies `repository.json`, the complete packaged `open-energy-planner` directory
and the original release manifest without rebuilding or restamping them. The
branch starts from the first published source revision. Its original source
scaffold and workflow files remain unchanged. The source `ha_app/config.yaml`
is removed so Supervisor sees only the generated app, whose Docker build context
contains exactly the tested package files. Later publications replace that
directory and remove obsolete app files.

GitHub's `createCommitOnBranch` signs generated publication commits using the
existing workflow identity. This branch is a generated distribution channel,
not an implementation PR or a replacement for `main`. Publication checks GitHub's
Verified result and the full intended remote file identities after writing.
The expected branch head guards concurrent publishers. Retrying the identical
bundle makes no new commit and rechecks its signature and files. A different
bundle for the same version or an older stable version fails. Existing release
assets remain unchanged and the release stays a draft if app publication fails.
Rerun the failed publication job to resume from the original retained bundle.
A lost final publication response is recoverable from the now-public release only
when all original assets remain present and verify against the same run.
Never force-push this channel
or replace tested assets to make a retry succeed.

Merging this distribution support does not create a release or install OEP on
any Home Assistant instance. The first stable release must finish full release
CI and publication before either user installation channel is advertised as
available. Integration and app updates remain separate HA actions. Users must
keep both components on the same release and preserve their data when changing
from a local administrator-managed app to the public repository identity.

## Bundle contents and recovery

The app repository includes `icon.png` and `logo.png` beside `config.yaml` so
Home Assistant can display its artwork in Apps. Both files reuse the integration's
canonical `custom_components/open_energy_planner/brand/icon.png`. The package
builder validates this input before copying it and includes both images in the
checksummed app archive. Reload the Supervisor App Store after installing artwork
and verify that the app reports `icon: true` and `logo: true`.

Publication uploads the manifest first. A retry downloads that manifest's original
tested attempt and verifies every existing asset before uploading missing files.
Before any asset exists, publication uses the successful quality job's build
attempt, including a publish-only retry that does not rerun the quality job.
Even a full workflow rerun retains the first published bundle identity. Conflicts,
changed tags or another workflow run fail without replacing assets. Release CI
artifacts include their attempt in the name and are retained for 14 days. Recovery
after expiry requires manual handling of the original bundle. No assets are deleted
or overwritten automatically.

GitHub Actions builds both installation artifacts in one workflow. The bundle
builder stamps the same version, build number and full Git commit into each
artifact's `build-info.json`. The build number is
`github.run_number.github.run_attempt`, for example `142.2`. Development builds
and official releases use the same Checks workflow counter. A retry has a
distinct attempt. The commit identifies source,
while the bundle manifest's SHA256 hashes identify the exact delivered artifacts.
The version/build identity alone is not a binary reproducibility guarantee.

When main reuses an identical fully tested PR candidate, its Actions summary links
the original candidate run, installation artifact and build. That main run creates
no replacement bundle and does not restamp the original revision or build number.
Use the original candidate bundle and verify its manifest and checksums. A missing
or expired candidate artifact causes a full main run instead. See
[review and CI stages](CI-STAGES.md#reuse-an-identical-tested-merge-on-main).

Focused product candidates retain their original matched bundle and separate
selected-suite reports. An identical verified main merge may reuse both only
after the first parent's policy independently confirms the exact required
profile. A focused marker proves selected coverage and never becomes a full
validation marker or deployment authorization. Existing persistent-installation
and release gates remain unchanged. No replacement artifact is built or restamped.

Strict test-only candidates publish test reports without an installation bundle
or deployment build identity. An identical verified main merge may reuse that
profile-bound report evidence after independent first-parent policy verification.
It does not create or replace a deployable artifact. Product updates still need
their own successfully tested matched installation bundle.

Identity is read once when each Python process loads its package. It never reads
the current Git checkout, runtime environment or a changed identity file to claim
an update has loaded. Both artifacts must be installed together. Restart Home
Assistant Core after replacing integration files. Reloading a configuration entry
does not reload imported Python modules or their cached identity. Rebuild/restart
the app as appropriate.
For non-release candidates that publish installation artifacts, CI creates a development bundle with internal version
`0.0.0.dev0` and a real build number. The sidebar displays Development rather than
an official release number. This works before the first GitHub release and for
later untagged builds. Checked-in source manifests are development templates and
are checked for consistency. They do not determine published release versions.
Raw source runs have no CI build number and show Development for both fields.
`package_release` can also package committed local sources without a CI build
number. Such bundles cannot pass numbered-build deployment verification.

## Where to see it

Every app page displays Version and Build at the bottom of the
sidebar. On mobile, open Menu and scroll to its bottom. Only a version/build
mismatch adds an error and the integration's own version and build as visible text.
Matching identities, absent contact and failed status reads show no integration row.
The check refreshes every 15 seconds. Touch users do not need a tooltip to identify
which component differs. The backend expires integration contact after 30 seconds.
This is recent identity evidence, not proof that a process will remain running.
Home Assistant device information also exposes the loaded release version.

To build a tagged bundle explicitly, use:

```console
python -m script.release.package_release .local/bundle --release-tag v0.3.0 --build-number 142.2
```

Release CI supplies both arguments. Other CI runs supply the build number.
Do not invent a CI build number for manual
installations. A published release uses the same version for app and integration.

The existing public setup-session metadata now includes these nonsecret version
details. Credentials are never included. The full deployment-verification endpoint
`GET /v1/version` requires the normal app token or trusted Supervisor ingress.

## Runtime and deployment checks

The integration identifies its loaded version and build in every API
request. The app rejects mismatches before executing the request. The integration
also rejects missing or different response identity. The pinned TLS peer gateway
forwards these identity headers in both directions. A mismatch uses the existing
action-required notification. It accepts no new commands from the mismatched app.
A confirmed release or build mismatch withdraws previously accepted commands.
For an officially paired app, the integration follows a newly installed Marketplace
release before Core restarts. It identifies the Marketplace entity by repository
ID, takes the app slug from the authenticated pairing and verifies that the
Supervisor repository points to the official app-store branch. It reads the
current offer directly from Supervisor. It records a refresh
and an update attempt before sending each request so an interrupted Core can
verify the result without issuing the same request twice. Supervisor installs
its current offer, so the integration checks both before and after the update.

The reverse direction corroborates the newer runtime release with the installed
app from the verified Supervisor repository. An authenticated planning status
request must reach the running app and identify the target release. The storage
gateway returns an unavailable response while conversion or startup is pending.
The integration targets only its official Marketplace update entity and supplies
the exact version reference currently offered to the standard HA update service.
If the offer differs or is missing, OEP records one refresh per target release
and refreshes only its repository, using the same operation as Marketplace's
Refresh information command. It then reads the actual update entity again.
The Marketplace warning must already have been accepted in HA. The integration
records the request before dispatch. A previously requested installation is
observed through Marketplace state and is never automatically repeated if the
outcome is uncertain. Once Marketplace and Core agree that the requested
integration release is installed and loaded, the request is closed. If the
official app has advanced again, the next matching release can proceed.
Same-release build mismatches and older releases do not initiate an update.
The normal paired exchange verifies the loaded build after Core restarts.

Planner and database availability are separate from Supervisor's installed
version. A Core-only restart loads the installed integration without stopping
the app or its schema conversion while the database stays reachable. Successful
app startup and matching loaded identities are both required before the
command exchange resumes.

```mermaid
sequenceDiagram
    participant App as Planner app
    participant HA as OEP integration in Core
    participant Market as HA Marketplace
    participant Supervisor
    alt App updated first
        App->>App: Finish any schema upgrade and startup
        HA->>App: Confirm authenticated runtime release
        HA->>Supervisor: Verify the installed official app
        HA->>Market: Refresh repository once if the matching offer is missing
        HA->>Market: Install the exact offered integration release
    else Integration updated first
        Market-->>HA: Publish the newly installed integration release
        HA->>Supervisor: Refresh the store once if the matching offer is missing
        HA->>Supervisor: Install the matching app release and verify it
    end
    Note over HA,App: User restarts Core after the integration files are installed
    HA->>App: Resume after startup with matching loaded release and build
```

For a user-managed numbered installation with an existing secure loopback connection, run the checker against the expected bundle manifest:

```console
python -m script.release.verify_deployment http://localhost:18099 path/to/release-manifest.json
```

Supply the existing token through `OEP_API_TOKEN`. The checker requires recent
integration contact and exact equality with the expected version and numbered CI
build. Matching each other is insufficient. Both components must match the supplied
manifest, including when intentionally deploying an older bundle. Unnumbered
source builds cannot pass.
The commit stays internal in the package and manifest for maintainers. It is not
displayed or used for runtime compatibility. A failed check exits nonzero.
The checker permits HTTP only on loopback. Use verified HTTPS ingress or an
existing secure loopback tunnel for a remote/native installation. It rejects
redirects and oversized responses. This does not change HA's network settings.
Run this for the numbered product installation being verified. Source-only developer runs stay unnumbered and do not require a transfer bundle. The checker verifies loaded version/build identities,
not device behaviour, solver quality, database integrity or product readiness.
There is no deployment automation in the Checks workflow. Any separately authorized product deployment
automation must invoke this checker after both components are loaded. Personal VM deployment is not part of this repository's developer or merge workflow.

Tests cover artifact identity and hashes, malformed build numbers, both directions
of mismatch detection, expiry and authentication, plus desktop/mobile and ingress
sidebar presentation. Existing real-HA chain tests cover the loaded integration
and the TLS gateway alongside the full app.
