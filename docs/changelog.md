(changelog)=

# Changelog

This changelog documents user-relevant changes across this repository (charms, applications, GitHub Actions, and dashboards).

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

Each revision is versioned by the date of the revision.

## 2026-12-17

- `garm`: ship the GitHub Linux runner bootstrap with the charm so it can be updated independently of GARM. Existing deployments keep their managed template IDs and runner settings.

## 2026-12-15

- `planner`: remove the retired `github-runner-planner` charm, planner workload, rock build, Terraform module, and its dedicated CI, tests and documentation.
- `webhook-gateway`: remove the retired `github-runner-webhook-gateway` charm, workload, rock build, Terraform module and dedicated CI, tests and documentation, together with the unused shared Go code, `waiting-p80-report` CLI, and legacy integration-test GitHub secrets.

## 2026-12-14

- `garm`: build all Go components with Go 1.27, matching the LXD provider's minimum version. This fixes rock builds selecting Go 1.26 from conflicting build-snap channels in the shared build environment.

## 2026-12-10

- `garm`: retire a replaced scale set generation at capacity zero instead of disabling it. An `enabled=false` scale set closes GARM's listener, but GitHub still routes a fraction of jobs to it, where they wait until timeout; keeping the scale set enabled at zero capacity routes none. The predecessor is disabled and deleted only once it reports no runners, so a running job is never cut short. See [GARM discussion #999](https://github.com/cloudbase/garm/discussions/999).

## 2026-12-08

- `garm`: the GARM Grafana dashboard now only shows metrics from `garm` charm deployments, whatever their application name, so its panels no longer include matching metrics from other charms.
- Update the GARM deployment tutorial to spawn real runners with the LXD provider. It installs LXD on the workstation, fronts GARM with Gateway API Integrator using the host address, builds an LXD image with the latest GitHub Actions runner cached, configures an LXD-backed scale set, and runs a GitHub Actions workflow on the resulting virtual machine. The cached runner image is required because GARM's current agent-mode install can mistake its work directory for a cached runner. The OpenStack placeholder deployment is removed; the LXD how-to remains for remote servers and advanced configuration.

## 2026-12-07

- `garm`: support GARM runners on riscv64. The rock now ships garm-agent for riscv64, so these runners can use agent mode, and bumps `garm-provider-lxd` to v0.1.6, which accepts ppc64le, s390x and riscv64 instances. GitHub publishes no riscv64 runner binaries; GARM takes them from the default `runner-releases-url`, whose riscv64 build is experimental and self-contained, so runner images need no extra runtime.
- `garm-configurator`: add the `enabled` option (default `true`). Setting it to `false` holds the scale set at zero runner capacity in GARM: its listener keeps polling with capacity 0, so GitHub Actions stops routing new jobs to it, idle runners are reaped, and runners mid-job finish. The configuration is kept, so `true` restores it. Upgrade `garm` before `garm-configurator`.

## 2026-12-04

- `garm`: rename the `runner-tools-metadata-url` option to `runner-releases-url`. The default and behavior are unchanged. **Breaking change:** a deployment that set `runner-tools-metadata-url` must set `runner-releases-url` instead, or GARM goes back to the default releases.

## 2026-12-02

- `garm`: ship a GARM Grafana dashboard through the `grafana-dashboard` relation. It shows runner status, job status, active and new instances per provider, and runner and GitHub error rates, filtered by the Juju model, application and unit.

## 2026-11-27

- `docs`: add a how-to guide for putting GARM behind HAProxy with TLS termination, restricted metrics access, and a cross-model ingress relation.

## 2026-11-25

- `garm-configurator`: add `provider-type: lxd` and the LXD provider options `lxd-api-url`, `lxd-project-name`, `lxd-secure-boot`, and the `lxd-client-certificate`, `lxd-client-key`, and `lxd-server-certificate` secrets. OpenStack remains the default, so existing deployments are unchanged; when LXD is selected the charm forwards the LXD provider settings and certificate secret URIs to `garm`. LXD runners are virtual machines and require LXD 6.7 or later; with the LXD provider, `flavor` names an existing LXD profile in the configured project.
- `garm`: render the `garm-provider-lxd` configuration and its client and server certificate files from the `garm-configurator` relation, and create LXD-backed scale sets. The provider includes the `ubuntu` image remote by default, so a scale set image such as `ubuntu:24.04` is pulled from the Ubuntu simplestreams catalogue. The provider uses the `boot.mode` instance option for virtual machines.

## 2026-11-24

- `garm`: the rock now ships garm-agent for armhf, so armhf runners can use agent mode. These runners previously logged `agent mode enabled but no tools available` and did not run in agent mode.

## 2026-11-23

- `garm`: support GARM runners on s390x and ppc64le. GitHub publishes no runner binaries for these architectures, so the new `runner-tools-metadata-url` option points GARM at a GitHub releases page that does. It defaults to `https://api.github.com/repos/canonical/github-actions-runner/releases`. GARM uses these releases in place of GitHub's runner binaries for every OS and architecture they cover, amd64 and arm64 included; set the option to an empty string to use only GitHub's. The workload is bumped to a GARM revision with this feature and to `garm-provider-openstack` v0.1.6, which accepts s390x and ppc64le instances, and the rock now ships garm-agent for both architectures so these runners can use agent mode. Their images need the .NET 8 runtime installed, because these runner builds are not self-contained.
- `garm-configurator`: build the relation payload from the shared `ScalesetConfig` and `ProviderConfig` models instead of a hand-built databag dictionary. The scaleset and runner fields are saved with `encoder=str` and the provider credentials stay JSON-encoded, so a `garm` unit running the previous relation library keeps reading the same wire format after the configurator is refreshed. **Breaking change:** the configurator now publishes the provider credentials and creates the OpenStack password and GitHub App private key secrets as soon as the `garm-configurator` relation exists and the unit is leader, instead of waiting for an image. A fresh deployment therefore registers the provider and credentials first and adds the scale set once an image is available.

## 2026-11-12

- `garm`: stop applying configuration changes when a `garm-configurator` relation publishes an incomplete provider, such as one whose OpenStack password secret is not yet readable. The charm previously restarted GARM with the incomplete provider and recorded it, so the scale sets using that provider failed and later hooks error. The unit now goes to `Blocked` with `Incomplete provider config: <provider>` and leaves GARM running with its existing provider and scale set configuration until the relation data is complete.

## 2026-10-25

- `garm`: bump the GARM workload to reduce the chance of runners getting stuck. GARM now bounds every non-migration PostgreSQL query with a timeout instead of waiting forever on a hung query or row lock, cleans up runners left in `creating` when recording them as `running` fails, and no longer deadlocks when an instance and its scale set are updated concurrently.

## 2026-10-21

- `garm`: job steps now see `USER` and `LOGNAME` set to the account their UID resolves to, so `usermod -aG <group> $USER` followed by `sg <group>` works on GARM runners. This works around the duplicate-UID account layout of the runner images; removal is tracked in [#438](https://github.com/canonical/github-runner-operators/issues/438).
- `garm-configurator`: add the optional `security-group` configuration, which the `garm` charm passes to the OpenStack provider as the scale set's `security_groups` extra spec. Runners in a project otherwise share its default security group, so they can reach each other and a compromised job can attack its peers; set `security-group` to a group that isolates them. The group applies to runners created after it is set; runners that already exist keep the group they were launched with.
- `garm`: keep a removed configurator's provider published until the last scale set that uses it is gone, so removing a `garm-configurator` relation finishes instead of retrying until the five-day drain deadline. The charm records the provider set it starts GARM with, adds providers as configurator applications relate, and removes one only once no scale set refers to it — the provider is dropped on a later reconcile, after its scale sets are deleted.
- `garm` upgrade note: deployments already stuck before this release do not recover on upgrade, because the removed configurator's credentials are no longer available to the charm. Relate the same configurator application again — its unit name reproduces the missing provider name — so the provider is republished and the drain resumes; a scale set whose runner is stuck in the `deleted` status can also be cleared by hand.

## 2026-10-16

- `garm`: name runners after their scale set (for example `my-scaleset-dvnyp5dm3sm`) instead of GARM's default `garm-<id>`. The prefix is the scale set name in lowercase, with every run of characters other than letters and digits replaced by a hyphen, and truncated to 40 characters so the runner name still fits a 63-character hostname. Existing scale sets are updated in place; runners created before the update keep their names.

## 2026-10-15

- `garm`: bump the GARM workload so that it starts on PostgreSQL databases created by older GARM versions. On such databases, the previous workload failed a startup migration with `operator does not exist: text = uuid` and GARM did not start; GARM now converts the affected columns to the expected types on startup.

## 2026-10-07

- `garm`: bump the GARM workload so that scale set labels longer than 64 characters work on PostgreSQL. GARM stored labels in a `varchar(64)` column, so such a label failed with `value too long for type character varying(64)`; the column is now `varchar(255)`, and GARM migrates existing databases on startup.

## 2026-10-06

- `garm`: emit OWASP-structured security events (authentication, authorization, system, and user lifecycle) for the charm-managed GARM operations. Adds a `docs/reference/security-logs.md` reference page describing the security event feed and read-only access to it.
- `garm`: add vendor-neutral Sigma detection rules for the GARM security events under `docs/security/sigma/garm/`, with a `tox -e sigma-lint` validation environment.

## 2026-10-05

- `garm`: update GARM and the provider and agent build dependencies to include patched `golang.org/x/crypto`, retaining the scale set pool ID fix.

## 2026-10-01

- Documentation: add a security overview and secure-operation guide for the GARM and GARM configurator charms, and document security-sensitive charm reference information.
- `garm-configurator`: add the optional `image-visibility` configuration, which the `garm` charm passes to the OpenStack provider as the scale set's `image_visibility` extra spec. The provider resolves an image name among public images only by default, so a scale set whose image is private to its OpenStack project never boots a runner; set `image-visibility` to `private` for such an image. It accepts `public`, `private`, `shared`, `community`, or `all`, and has no effect when `image` is an image ID. Existing scale sets are unchanged while it is unset.

## 2026-09-30

- `garm`: fail the job when the configured `pre-job-script` exits with a non-zero code. Previously the failure was only logged and the workflow still ran.

## 2026-09-24

- `garm-configurator`: accept IPv4 address ranges in `aproxy-exclude-addresses`, in addition to individual addresses and CIDR networks.
- GARM E2E: rename the runner image secret and environment variable from `E2E_RUNNER_IMAGE_NAME` to `E2E_RUNNER_IMAGE_ID` to reflect its OpenStack image UUID value. Store the existing UUID under the new secret name before running the workflow; the old name is no longer read.

## 2026-09-23

- Add a GARM architecture overview that documents the GARM, GARM configurator, PostgreSQL, OpenStack, and observability integrations, along with the runner provisioning flow.
- `garm-configurator`: add the optional `image` configuration for selecting a runner image by stable OpenStack image name or image ID. The configured value takes precedence over the image builder relation, allowing deployments to promote the image behind a stable name without updating the scale set configuration. Existing deployments can continue to receive an image UUID through the `github_runner_image_v0` relation when `image` is unset. When neither source supplies an image, the configurator now reports Blocked instead of Waiting and GARM removes the scale set and its runners.

## 2026-09-17

- `garm`: run runners in GARM agent mode. The `garm` rock now builds the `garm-agent` binary for every architecture GARM can serve, and the charm publishes those binaries to GARM and switches agent mode on for each registered organization and repository. GARM serves the agent to each runner from its own store, so no runner and no GARM unit ever downloads an agent binary from github.com. The charm re-publishes a binary only when its checksum differs from the one already stored, so an agent upgrade shipped in a new rock revision costs one upload and no downtime. Existing deployments gain agent mode on upgrade with no operator action.
- `garm-configurator`: add the `enable-shell` configuration option, which turns on GARM's remote shell for the scale set so an administrator can open an interactive session on a runner through GARM. It defaults to on, and requires the `garm` charm to be reachable over a TLS ingress — the agent silently disables its own shell when the agent URL is a plain `ws://` one, so that a shell is never exposed unencrypted. Set it to `false` for scale sets where a GARM administrator should not be able to open a session on a runner.

## 2026-09-08

- Document the charm release pipeline from `latest/edge` through `latest/candidate` to `latest/stable`, including the production gate on the production pin.

## 2026-09-07

- `garm`: **breaking change** — a scale set's live name now carries a hash of its labels, so `runs-on: <configured name>` no longer routes jobs to it. GARM registers the scale set name as a GitHub `System` label alongside the configured ones, and that label is now `<configured name>-<label hash>` (for example `my-scaleset-1a2b3c4d`) rather than the name you configured. It also changes every time the labels do, so there is no stable name-derived label to route by: change any workflow using `runs-on: <configured name>` to use one of the scale set's configured labels instead. The configured name remains the operator-facing identity and is what the unit status reports.
- `garm`: apply scaleset label changes automatically. Labels are immutable once a GitHub scale set exists, so changing them in the `garm-configurator` relation data previously did nothing but log a warning telling the operator to remove and re-add the relation. The charm now applies a label change by creating a replacement scale set and retiring the one it replaces. Both generations run concurrently until the retired one has drained, so the idle runner count doubles for the duration; size the OpenStack quota accordingly. The unit stays active throughout and reports the changeover phase in its status.
- `garm`: on the first upgrade to the release carrying the change above, every existing scale set is replaced rather than renamed in place, because its un-suffixed name is not a generation of anything. The replacement is created and the old scale set is disabled, drained, and deleted in the same reconcile, so unlike a label change this one has a brief window where no scale set is listening for the labels; queued jobs wait for the replacement instead of being lost. A runner part-way through a job is left to finish and removed on a later pass, so no in-flight job is cut short. No operator action is required.

## 2026-09-04

- `garm`: bump the pinned GARM commit to pick up a fix for the scale set pseudo pool ID. GARM previously tagged OpenStack instances with a pool ID built from the scale set name, so a name over 10 characters produced a `garm-pool-id` server tag exceeding Nova's 60-character limit, failing every instance creation ([cloudbase/garm-provider-openstack#34](https://github.com/cloudbase/garm-provider-openstack/issues/34)). GARM now derives a fixed-length UUID for the pool ID instead, so scale set name length no longer affects the tag. The bump also required updating how the entrypoint launches GARM, to match a config-flag syntax change in the newer GARM version.

## 2026-08-24

- `garm`: remove a scaleset's runners before deleting the scaleset. GARM rejects deleting a scaleset that still owns runners, so removing every `garm-configurator` relation left the orphaned scalesets — and the runners they own — behind. The charm now disables an orphaned scaleset and removes its runners before deleting it, retrying on the next reconcile whatever it could not remove this time. A runner that is executing a workflow job is left to finish and cleaned up on a later pass, so the removal never fails a running job. If GitHub rejects a runner's removal as unauthorized (for example, expired credentials), the charm retries with GARM's GitHub Unauthorized bypass, which can leave the runner registered in GitHub, where it must be removed manually.

## 2026-08-19

- Add a tutorial for deploying GARM. It walks through a first GARM deployment on Canonical Kubernetes with PostgreSQL and the `garm-configurator`, ending with a runner scale set registered on a GitHub repository. OpenStack is represented by placeholder configuration and a stand-in image provider so the tutorial runs without a cloud, and a closing section states what changes for a deployment that boots runners.

## 2026-07-13

- `garm`: fix the SSH debug (tmate) connection details so the runner actually reads them. The `TMATE_SERVER_*` variables injected into the shared runner template were written to `/home/runner/.env`, but the GitHub Actions runner sources a `.env` file from its install directory (`/home/runner/actions-runner/.env`), so the debug-SSH server host, port, and fingerprints were silently ignored. They are now written to the `.env` file the runner reads, matching the per-scaleset runner options.
- `garm`: prevent the config-changed hook from failing on an already-initialized GARM. The charm's first-run check probed GARM's `controller-info` endpoint without a token and treated the resulting `401` (returned once GARM is initialized and requires auth) as a fatal error that aborted the hook on any config or charm change that rewrote the workload config — for example, a charm upgrade. The probe now treats `401` the same as `200`: both mean GARM is past its init gate and already initialized.
- `garm`: reliably apply proxy changes to the GARM workload. The charm gated the workload's Pebble layer rewrite on a hash of the on-disk config file, which excluded the proxy environment *values* — so changing or clearing a proxy value while the variable set stayed the same never rewrote the layer, leaving the old value in the plan. The on-disk file could also drift from the layer and wedge it permanently. The charm now compares the freshly rendered hash (which includes the proxy values) against the `config_hash` stored in the container's current Pebble plan, so proxy value changes and clears reliably replan the workload.

## 2026-07-12

- `garm`: fix the injected runner-option environment variables so the runner actually reads them. They were written to a file named `env`, but the GitHub Actions runner sources a `.env` file, so the Docker mirror, OpenTelemetry endpoint, job-started hook, and pre-job-script options were silently ignored. They are now written to the `.env` file the runner reads.
- `garm`: delete GARM scalesets when the `garm-configurator` relation is removed. Removing the relation left its scalesets registered in GARM (still shown by `garm-cli scaleset list`), because the charm's reconcile short-circuited on the now-missing relation before reaching the scaleset reconciler that prunes orphaned scalesets. The charm now still runs the reconcile when no configurator relation is present, so scalesets orphaned by the relation removal are disabled and deleted.

## 2026-07-09

- `garm`: apply the Docker registry mirror and runner host preparation on the runner. GARM runs the injected runner-install steps as the unprivileged `runner` user, but the Docker-mirror and host-prep steps ran without `sudo`, so writing `/etc/docker/daemon.json`, restarting Docker, and adding the runner to the `lxd`/`adm` groups all failed silently — the mirror and group membership were never applied. These steps now escalate with `sudo`, matching the rest of the install script.

- `garm`: fix runner provisioning on proxy-only networks. GARM injects a compiled-in wrapper as the cloud-init install script that must reach the GARM API before any runner-template content runs, so the aproxy bootstrap embedded in the template could never bring up egress in time and runners never registered. The aproxy setup is now delivered as a pre-install script (which GARM runs before the wrapper), apt updates are disabled on boot when a proxy is configured, and `snap set aproxy proxy=` now receives a bare `host:port` as aproxy requires.
- `garm`: fix a charm crash when a runner fails to provision. GARM reports the IaaS provider error as a base64 string in the instance's `provider_fault`, but the generated GARM API client expected an integer array and raised a validation error, aborting every reconcile until GARM removed the faulted instance. The client is now pinned to a GARM revision that declares its byte fields as base64 strings (upstream GARM #802), so faulted instances deserialize correctly.

## 2026-07-08

-  Add webhook gateway dashboard panels: three new panels show webhook ingestion, webhook delivery, and webhook redelivery for the webhook gateway. The panels are co-located in the planner dashboard for a better viewing experience, making webhook-related errors such as delivery failures easier to monitor.
-  Fix runner provisioning in the GARM workload: the OpenStack provider binary in the bare-base rock was built dynamically linked, so GARM could not execute it (`fork/exec /usr/local/bin/garm-provider-openstack: no such file or directory`) and no runners were spawned, even though the charm reported `active`. The provider is now built as a fully static, pure-Go binary, matching the GARM binary.
- `garm-configurator`: log the full config-validation detail when configuration is invalid. Juju truncates the blocked unit status to its first line, so a multi-line validation error (for example from an invalid runner option) was not fully visible. The charm now also logs the complete detail at warning level, so it is discoverable in `juju debug-log`.

## 2026-07-06

- `garm`: fix the application status freezing on a stale value. The charm wrote the unit status directly on its own reconcile paths, so the leader's application status was never refreshed and could stay stuck (for example showing `Waiting for pebble ready` while the unit was `active`). Status writes now go through the shared unit/application status helper so both stay in sync.

- `garm-configurator`: reject `max-runner=0` during config validation. GARM rejects scale set creation with `max_runners cannot be 0`, so the charm now surfaces the invalid configuration before publishing unusable scale set data to GARM.

## 2026-07-02

- Fix GARM organization and repository registration: the charm now sets a webhook secret when registering entities. GARM requires a non-empty webhook secret to register an org/repo, so registration previously failed with an opaque server error and scalesets were never created. The charm generates a throwaway secret automatically, so no operator configuration is required.

- Fix TLS verification in the GARM workload: the GARM rock is built on a bare base and previously shipped without a CA trust store, so GARM's statically-linked binary rejected every HTTPS certificate (including GitHub's) with `x509: certificate signed by unknown authority`. The rock now bundles the system CA certificates.

## 2026-06-30

- Register GARM organization and repository entities from the garm-configurator relation over the GARM REST API, binding each to its managed GitHub App credential. Entities are now created before scalesets are reconciled, so scalesets no longer wait indefinitely for an org/repo that nothing registered. Registration is best-effort: if GARM cannot register an entity yet (for example GitHub is briefly unreachable), the charm defers and retries rather than failing the whole sync. Entities that fall out of the relation are deleted once their scalesets have drained.

## 2026-06-29

- Implement the webhook redelivery service.
- route the GARM charm's outbound traffic through the Juju model proxy: model-level `juju-http-proxy`/`juju-https-proxy`/`juju-no-proxy` settings are now applied to GARM and forwarded to the OpenStack provider executable, so OpenStack and GitHub API calls egress via the proxy.

## 2026-06-26

- Sync GARM GitHub App credentials from the garm-configurator relation over the GARM REST API, without restarting the service. Only the built-in `github.com` endpoint is supported.
- `garm-configurator`: add a new required `github-app-id` config option (the numeric GitHub App ID, which GARM uses to authenticate the App) and remove the unused `github-app-client-id` option (GARM authenticates Apps by app ID, not the OAuth client ID). Existing deployments must set `github-app-id`. The `github-app-id` and `github-app-installation-id` options are now integer-typed, so non-numeric values are rejected at config-set time.

## 2026-06-24

- Add debug-ssh relation support for the GARM charm. This allows the GARM charm to be integrated with the tmate-ssh-server charm to enable remote debugging of the runner spawned by the GARM charm.

## 2026-06-23

- `waiting-p80-report`: count only jobs we own (those with a non-NULL `assigned_flavor`). Jobs served by runners we don't manage — for example, third-party self-hosted runners on repositories we ingest webhooks from — never match a flavor and were skewing the reported P80. Caveat: for date ranges before the 2026-06-18 case-insensitive label-matching fix, some owned completed jobs were left with a NULL `assigned_flavor` and are likewise excluded, so `sample_count` may be lower than the true total for those older ranges.

## 2026-06-22

- `waiting-p80-report`: clamp negative waiting times (clock skew, `started_at < created_at`) to 0 instead of excluding those jobs. Previously dropping them removed the fastest jobs from the population and biased the reported P80 upward.

## 2026-06-19

- add `waiting-p80-report` standalone CLI that extracts the daily P80 of job waiting time from the planner's PostgreSQL database into a CSV. Not part of the planner charm; no charm or migration change.

## 2026-06-18

- match planner runner labels case-insensitively, so jobs requesting GitHub's implicit label casing (e.g. `X64`, `Linux`) match flavors defined in lowercase. A migration converts existing labels to lowercase and reassigns jobs previously left unmatched due to casing.
- Migrated the RTD documentation URL under the Canonical domain.

## 2026-06-16

- Add Garm configurator relation with GARM charm and write OpenStack provider related toml configurations.

## 2026-06-15

- export GARM Prometheus metrics via the `metrics-endpoint` integration, with JWT authentication disabled on the `/metrics` endpoint. GARM serves its API and metrics on a single fixed port (8080); the framework's `app-port`/`metrics-port`/`metrics-path` options are not used.

## 2026-06-12

- add GARM HTTP API client to the GARM charm: auto-generates admin credentials on first install, calls the GARM `/first-run` endpoint automatically on startup, and stores credentials in a Juju secret (`garm-admin-credentials`).

## 2026-06-08

- reorder the template variables in the GitHub runner VM hostmetrics dashboard.
- add PostgreSQL relation support for persistent storage.

## 2026-06-04

- add GARM Scaleset configurations for the GARM configurator charm.

## 2026-06-03

- update the `includeAll` setting of the `github_runner`, `github_run_id`, and `github_run_attempt` variables for a better dashboard default experience.

## 2026-06-02

- add OpenStack and GitHub creds/configs for the GARM configurator charm.

## 2026-05-25

- add GARM (GitHub Actions Runner Manager) 12-factor charm scaffold with ROCK image, Juju secret management, and TOML config rendering.

## 2026-05-21

Improve the GitHub runner VM hostmetrics dashboard to include the `github_run_id` and `github_run_attempt` attributes.

## 2026-04-22

- add action to allow workflow authors to opt in to forwarding specific log files from self-hosted GitHub runners to Loki through the OpenTelemetry Collector snap.

## 2026-04-13

- add 5xx error logging to planner routes.
