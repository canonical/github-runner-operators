---
myst:
  html_meta:
    "description lang=en": "A step-by-step tutorial for deploying the GARM charm and spawning LXD runners for the first time."
---

(tutorial_garm)=

# Deploy the GARM charm for the first time

GARM (GitHub Actions Runner Manager) deploys and manages self-hosted GitHub Actions runners. The
GARM charm runs GARM on Kubernetes, backed by PostgreSQL, and takes its runner configuration from
the GARM configurator charm.

GARM supports the OpenStack and LXD providers. This tutorial uses the LXD provider, which creates
runners as virtual machines on a local LXD server. LXD can run alongside GARM on the same
workstation, so you can spawn real runners without setting up an OpenStack cloud.

In this tutorial you will deploy GARM, connect it to a repository of your own through a GitHub App,
watch it boot a runner virtual machine, and run a workflow job on that runner. You can then use the
same deployment to experiment with self-hosted runners.

## What you'll do

1. Install and initialize LXD, Juju, and Canonical Kubernetes.
1. Create a GitHub App.
1. Deploy GARM, PostgreSQL, and an ingress.
1. Build a cached runner image.
1. Deploy and configure an LXD-backed scale set.
1. Watch GARM create and register a runner virtual machine.
1. Run a workflow job on the runner.
1. Clean up the environment.

## What you'll need

- An AMD64 workstation running Ubuntu 24.04 LTS, with hardware virtualization enabled, at least 4 CPU
  cores, 8 GB of RAM, and 50 GB of disk space. LXD runners are virtual machines, so the machine
  must provide `/dev/kvm`.
- A GitHub repository that you administer. The tutorial registers a runner scale set on it. A
  scratch repository is a good choice.
- Permission to create a GitHub App in your account or organization.
- Internet access to download the LXD image, the charms, and the GitHub Actions runner.

```{tip}
On a Linux host, you can use Multipass to create an isolated environment:

    multipass launch 24.04 --name garm-tutorial-vm --cpus 4 --memory 8G --disk 50G
    multipass shell garm-tutorial-vm

Nested virtualization is enabled by default on Ubuntu hosts, so LXD can create virtual machines
inside the Multipass VM. It is not available on macOS or Windows, so use a Linux machine there.
```

### Install and initialize LXD

LXD creates the runner virtual machines. GARM requires LXD 6.7 or later, because the provider uses
the `boot.mode` instance option that LXD added for virtual machines in that release.

If LXD is already installed, refresh it to the current release. Otherwise install it:

```bash
sudo snap refresh lxd --channel=latest/stable || sudo snap install lxd --channel=latest/stable
```

Verify the version:

```bash
lxd --version
```

The output must be 6.7 or later, for example:

```{terminal}
:output-only:

6.10.3 LTS
```

Initialize LXD. Skip this command if LXD is already initialized:

```bash
sudo lxd init --auto
```

Add your user to the `lxd` group so that the `lxc` commands work without `sudo`, then start a shell
with the new group membership:

```bash
sudo usermod -aG lxd "$USER"
newgrp lxd
```

Check that the machine can run virtual machines:

```bash
sudo apt install -y cpu-checker
kvm-ok
```

The command must report that KVM acceleration can be used:

```{terminal}
:output-only:

INFO: /dev/kvm exists
KVM acceleration can be used
```

If it does not, LXD cannot create virtual machines on this machine. Enable hardware virtualization
in the firmware, or run the tutorial on a machine that provides it.

### Install Juju and Canonical Kubernetes

The GARM charm is a Kubernetes charm. It can run on MicroK8s, Canonical Kubernetes, or another
Kubernetes cloud that Juju supports; this tutorial uses Canonical Kubernetes, which is the
recommended choice. GARM also needs an ingress address that the runner virtual machine can reach:
GARM derives its callback and metadata URLs from its ingress URL, and the in-cluster service
address is not reachable from a runner.

[Concierge](https://github.com/canonical/concierge) installs and configures Juju and Canonical
Kubernetes. Create a Concierge configuration that pins the load balancer to this machine's address:

```bash
HOST_IP=$(ip route get 1.1.1.1 | grep -oP 'src \K\S+')

cat <<EOF >concierge.yaml
juju:
  channel: 3.6/stable
providers:
  k8s:
    enable: true
    bootstrap: true
    channel: 1.34-classic/stable
    features:
      local-storage:
        enabled: "true"
      load-balancer:
        cidrs: "$HOST_IP/32"
        l2-mode: "true"
EOF
```

The `cidrs` value gives the ingress the workstation's own address. The runner virtual machines
reach that address through the host, and GARM advertises it in the runner configuration. Use a
static address for the tutorial: `HOST_IP` is also the LXD API address and the address in the
certificate GARM pins. If the address changes, update the Concierge configuration, bootstrap the
cluster again, and update LXD and the configurator as well.

```{important}
Canonical Kubernetes refuses to bootstrap while the `microk8s` snap is installed, and `kubectl`
cannot be installed while MicroK8s owns the `kubectl` alias. Concierge reports only
`failed to install K8s: context deadline exceeded`, so check for MicroK8s first if the next step
fails. On a machine you want to keep MicroK8s on, run the tutorial in a virtual machine as
described above, or deploy GARM on the existing MicroK8s instead of Canonical Kubernetes.
```

Install Concierge and apply the configuration:

```bash
sudo snap install --classic concierge
sudo concierge prepare -c concierge.yaml
```

Concierge installs Juju and Canonical Kubernetes, enables local storage and the load balancer, and
bootstraps a Juju controller. This takes several minutes. Verify the result:

```bash
juju controllers
sudo k8s status --wait-ready
```

If Concierge did not bootstrap a controller, run:

```bash
juju bootstrap k8s tutorial-controller
```

The tutorial also uses `curl` and `jq`:

```bash
sudo apt install -y curl jq
```

### Create a GitHub App

GARM authenticates to GitHub as a GitHub App. Create one at
[https://github.com/settings/apps/new](https://github.com/settings/apps/new):

1. Give the app a name, and enter any URL as the homepage URL.
1. Under **Webhook**, clear the **Active** checkbox. Scale sets poll GitHub for jobs, so GARM does
   not need to receive webhooks.
1. Under **Permissions > Repository permissions**, grant:
   - **Actions**: Read and write
   - **Administration**: Read and write
1. Create the app, then select **Generate a private key** and save the downloaded `.pem` file in
   your home directory.

Note the **App ID** shown at the top of the app's settings page.

Finally, select **Install App** and install it on the repository you want to add runners to. After
installing, the browser URL ends in the installation ID:
`https://github.com/settings/installations/<installation-id>`. Note that number as well.

```{important}
Save the private key somewhere under your home directory. Juju is a strictly confined snap and
cannot read files in `/tmp`.
```

## Set up the environment

Create a model to keep this tutorial's workload separate from your other work:

```bash
juju add-model garm-tutorial
```

## Deploy GARM, PostgreSQL, and the ingress

GARM stores its state in PostgreSQL, and takes its runner configuration from the configurator.
Runner virtual machines reach GARM through a traefik ingress, so deploy all three:

```bash
juju deploy garm --channel latest/edge
juju deploy postgresql-k8s --channel 16/stable --trust
juju deploy traefik-k8s --channel latest/stable --trust
juju integrate garm postgresql-k8s
juju integrate garm:ingress traefik-k8s
```

GARM reports `missing integrations: postgresql` until PostgreSQL finishes bootstrapping and hands
over its credentials, which takes a few minutes. It then waits for the scale set configuration that
the next steps supply.

Watch the deployment settle with `juju status --watch 5s`. Wait until traefik reports that it is
serving, because GARM reads its callback and metadata URLs from the ingress. The status message
includes the ingress URL:

```{terminal}
:output-only:

App                 Version  Status   Scale  Charm              Channel        Rev  Address         Exposed  Message
garm                         waiting      1  garm               latest/edge     95  10.152.183.123  no       Waiting for garm-configurator relation
postgresql-k8s      16.14    active       1  postgresql-k8s     16/stable      927  10.152.183.82   no
traefik-k8s                  active       1  traefik-k8s        latest/stable  253  10.152.183.50   no       Serving at http://192.168.1.10
```

The address in the traefik status message is the `HOST_IP` value from the Concierge configuration.
If it is not, stop here and check the load-balancer configuration before continuing.

## Configure the LXD provider

Deploy the configurator:

```bash
juju deploy garm-configurator --channel latest/edge
```

The configurator connects to the LXD API over HTTPS, using a client certificate and key. Enable
the API, trust the certificate, and pass the credentials to the configurator as Juju secrets.

### Enable the LXD HTTPS API

Enable the API and confirm that the project and profile the runners will use exist:

```bash
lxc config set core.https_address :8443
lxc project list
lxc profile list --project default
```

The `default` project and the `default` profile are enough to start. The `flavor` option later
refers to the profile by name. For heavier jobs, create a profile with more CPU and memory and use
its name instead.

### Generate and trust a client certificate

Create a working directory and generate an ECDSA client certificate and key for GARM:

```bash
mkdir -p ~/garm-tutorial
cd ~/garm-tutorial

openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 \
  -sha256 -days 3650 -nodes \
  -keyout client.key -out client.crt \
  -subj "/CN=garm-configurator" \
  -addext "extendedKeyUsage=clientAuth"
```

Add the certificate to the LXD trust store:

```bash
lxc config trust add --name garm-configurator client.crt
```

LXD authenticates the client certificate; it does not need to be signed by a public CA.

The LXD server certificate is self-signed, so GARM also needs it to verify the server. Save it:

```bash
lxc query /1.0 | jq -r '.environment.certificate' > server.crt
```

### Create the Juju secrets

The client certificate, client key, server certificate, and GitHub App private key are passed as
Juju secrets. Create them and grant them to the configurator. Replace the path with your own
private key:

```bash
CERT=$(juju add-secret lxd-client-cert value#file=client.crt | tail -1)
KEY=$(juju add-secret lxd-client-key value#file=client.key | tail -1)
SRV=$(juju add-secret lxd-server-cert value#file=server.crt | tail -1)
GHKEY=$(juju add-secret github-app-private-key value#file="$HOME/your-app.private-key.pem" | tail -1)

for secret in "$CERT" "$KEY" "$SRV" "$GHKEY"; do
  juju grant-secret "$secret" garm-configurator
done
```

Each command prints the secret URI, which the shell variables capture. Keep using the same shell
for the rest of the tutorial, so that the secret variables and `HOST_IP` are still set. Otherwise,
paste the URIs into the configuration command below and set `HOST_IP` again.

### Build a cached runner image

```{caution}
A runner started from the stock `ubuntu:24.04` image never installs the GitHub Actions runner, so
it stays offline and runs no jobs. Until that is fixed, build an image with the runner cached at
`/home/runner/actions-runner` and use its alias as the `image` value. This step exists only for
that reason: it is tracked in
[issue #505](https://github.com/canonical/github-runner-operators/issues/505), so if that issue is
closed, check whether a stock image works and you can skip this section.
```

Launch a temporary virtual machine and install the GitHub Actions runner in it:

```bash
lxc launch ubuntu:24.04 garm-runner-image --vm

cat >~/garm-tutorial/build-runner-image.sh <<'EOF'
#!/bin/bash
set -euo pipefail

id runner >/dev/null 2>&1 || useradd --create-home --shell /bin/bash runner

mkdir -p /home/runner/actions-runner
cd /home/runner/actions-runner

curl --retry 5 --retry-delay 5 --retry-connrefused --fail -L \
  -o runner.tar.gz \
  https://github.com/actions/runner/releases/download/v2.338.2/actions-runner-linux-x64-2.338.2.tar.gz
tar xf runner.tar.gz
rm runner.tar.gz

./bin/installdependencies.sh

chown -R runner:runner /home/runner/actions-runner
EOF

until lxc exec garm-runner-image -- true 2>/dev/null; do
  sleep 5
done

lxc file push ~/garm-tutorial/build-runner-image.sh \
  garm-runner-image/root/build-runner-image.sh
lxc exec garm-runner-image -- bash /root/build-runner-image.sh
```

The version `2.338.2` is a pinned runner release. GitHub supports the latest runner release (n) and
the previous release (n-1), and supports n-1 for 30 days after n is released. Use a supported
release, and rebuild the image when the runner version falls out of support. See the
[runner releases](https://github.com/actions/runner/releases).

Stop the temporary virtual machine, publish it as an image, and remove the temporary machine:

```bash
lxc stop garm-runner-image
lxc publish garm-runner-image --alias garm-runner-24.04
lxc delete garm-runner-image
```

### Configure the scale set

Configure the configurator. Replace every value written in angle brackets with your own — the app
ID and installation ID you noted earlier, and your repository:

```bash
juju config garm-configurator \
  provider-type=lxd \
  lxd-api-url="https://$HOST_IP:8443" \
  lxd-project-name=default \
  lxd-secure-boot=false \
  lxd-client-certificate="$CERT" \
  lxd-client-key="$KEY" \
  lxd-server-certificate="$SRV" \
  github-app-id="<app-id>" \
  github-app-installation-id="<installation-id>" \
  github-app-private-key="$GHKEY" \
  name="tutorial-scaleset" \
  flavor="default" \
  os-arch="amd64" \
  image="garm-runner-24.04" \
  min-idle-runner=1 \
  max-runner=1 \
  enable-shell=false \
  labels="tutorial" \
  repo="<your-user>/<your-repo>"
```

The values that select the LXD provider are:

- `provider-type=lxd` selects the LXD provider instead of the default OpenStack provider.
- `lxd-api-url` is the LXD HTTPS API on the workstation.
- `lxd-project-name` is the existing LXD project that holds the runner profile.
- `lxd-secure-boot=false` starts the virtual machines without secure boot. Set it to `true` for
  images that support secure boot.
- `lxd-client-certificate` and `lxd-client-key` are the trusted client credentials.
- `lxd-server-certificate` pins the self-signed LXD server certificate.

The scale set options also apply:

- `flavor` is the name of an existing LXD profile. `default` uses the built-in profile.
- `image` is the alias of the cached runner image built in the previous step.
- `os-arch` must match the image architecture.
- `min-idle-runner=1` makes GARM create a runner before any job arrives.
- `max-runner=1` limits the scale set to one runner.
- `enable-shell=false` disables GARM's remote shell. The agent only enables its shell over TLS, and
  this tutorial's ingress uses plain HTTP.
- `labels` is the label a workflow uses in `runs-on`. The tutorial uses `tutorial`.

The configurator now reports that it is ready in the output of `juju status`:

```{terminal}
:output-only:

Unit                   Workload  Agent  Address     Ports  Message
garm-configurator/0*   active    idle   10.1.0.133         Ready
```

## Create and register a runner

Connect the configurator to GARM:

```bash
juju integrate garm garm-configurator
```

The configurator hands GARM the scale set configuration, and GARM registers the repository and the
scale set with GitHub. It then asks LXD for a virtual machine.

Run `juju status` to check the result:

```{terminal}
:output-only:

App                 Version  Status  Scale  Charm              Channel      Rev  Address         Exposed  Message
garm                         active      1  garm               latest/edge   95  10.152.183.123  no
garm-configurator            active      1  garm-configurator  latest/edge   87  10.152.183.87   no       Ready
postgresql-k8s      16.14    active      1  postgresql-k8s     16/stable    927  10.152.183.82   no
traefik-k8s                  active      1  traefik-k8s        latest/stable  253  10.152.183.50   no       Serving at http://192.168.1.10

Unit                   Workload  Agent  Address     Ports  Message
garm-configurator/0*   active    idle   10.1.0.133         Ready
garm/0*                active    idle   10.1.0.66
postgresql-k8s/0*      active    idle   10.1.0.54          Primary
traefik-k8s/0*         active    idle   10.1.0.50
```

An active GARM unit means the whole reconciliation succeeded, including the calls to GitHub. If
GARM reports `GARM sync failed` instead, its GitHub credentials were rejected — see
[Troubleshooting](#tutorial_troubleshooting) for possible reasons.

LXD downloads the `ubuntu:24.04` image the first time GARM creates a runner, so the virtual machine
can take several minutes to appear. List the LXD instances:

```bash
lxc list
```

Once the runner is booted, it is listed as a virtual machine:

```{terminal}
:output-only:

+-------------------------------+---------+---------------------+------+-----------------+-----------+
|             NAME              |  STATE  |        IPV4         | IPV6 |      TYPE       | SNAPSHOTS |
+-------------------------------+---------+---------------------+------+-----------------+-----------+
| tutorial-scaleset-xxxxxxxxxxx | RUNNING | 10.213.42.17 (eth0) |      | VIRTUAL-MACHINE | 0         |
+-------------------------------+---------+---------------------+------+-----------------+-----------+
```

GARM then installs the GitHub Actions runner in the virtual machine and registers it with GitHub.

Open your repository on GitHub and go to **Settings > Actions > Runners**. A runner scale set
named `tutorial-scaleset-fe30030e` is listed there, with an idle runner. GARM created it through
the GitHub Actions API using your GitHub App.

The `-fe30030e` suffix is a hash of the configured labels, which the charm appends so that a later
label change can be applied by replacing the scale set rather than editing it — GitHub fixes a
scale set's labels at creation. `tutorial-scaleset` stays the logical name you configure; only the
live name carries the suffix, and it changes whenever the labels do.

## Run a workflow job on the runner

Create `.github/workflows/garm-smoke-test.yaml` in the repository you configured:

```yaml
name: GARM smoke test

on:
  workflow_dispatch:

jobs:
  smoke-test:
    runs-on: tutorial
    steps:
      - name: Show the runner
        run: |
          hostname
          uname -a
          systemd-detect-virt
```

Commit the workflow to the repository's default branch. Open the repository on GitHub, select
**Actions > GARM smoke test**, and run the workflow.

The job is assigned to the scale set because it requests the `tutorial` label. Route jobs by a
configured label rather than by the scale set name: the live name carries the label hash described
above and changes on every label change, so `runs-on: tutorial-scaleset` matches nothing and
`runs-on: tutorial-scaleset-fe30030e` would stop matching the next time the labels change.

The job log prints the runner hostname, the kernel, and the virtualization type:

```{terminal}
:output-only:

tutorial-scaleset-xxxxxxxxxxx
Linux tutorial-scaleset-xxxxxxxxxxx 6.8.0-... #... SMP ... x86_64 x86_64 x86_64 GNU/Linux
kvm
```

Both `kvm` and `qemu` mean the job ran in a virtual machine; older systemd versions report `qemu`
for an LXD virtual machine. While the job runs, `lxc list` shows the same virtual machine. GARM may
create a replacement runner afterwards to keep one idle runner in the scale set.

Congratulations! You have a GARM deployment that creates real LXD runners and runs jobs on them.

(tutorial_troubleshooting)=

## Troubleshooting

**GARM reports `"boot.mode" isn't supported for "virtual-machine"`.** The LXD server is older than
6.7. Refresh LXD and wait for the scale set to reconcile again.

**`kvm-ok` reports that KVM is unavailable.** The machine cannot run LXD virtual machines. Enable
hardware virtualization in the firmware, use a Linux host that provides it, or enable nested
virtualization if you are working inside a virtual machine.

**`lxc` reports a permission error.** Your user is not in the `lxd` group. Log out and back in, or
run the command with `sudo`.

**GARM cannot connect to LXD.** Check that `core.https_address` is set, that `HOST_IP` is the
address GARM uses, and that the LXD API is reachable from the workstation:

```bash
curl -k "https://$HOST_IP:8443/1.0"
```

If the command succeeds but GARM still cannot connect, check that the cluster network can reach the
host address.

**GARM reports a certificate error when it contacts LXD.** The `lxd-server-certificate` secret does
not contain the LXD server certificate. Regenerate `server.crt` and update the secret.

**The runner never registers with GitHub.** The runner must reach GARM's callback and metadata
URLs. Check that the traefik status message is `Serving at http://<HOST_IP>`, that no firewall
blocks the runner network, and inspect `juju debug-log --include garm/0`.

**GARM reports `GARM sync failed`.** GARM could not complete a call to GitHub. The usual causes are
a wrong app ID or installation ID, a private key that does not belong to the app, or a GitHub App
that lacks the Actions and Administration permissions. Check the details with
`juju debug-log --include garm/0`.

**The configurator stays blocked on `Missing required configuration`.** The status message names
the first required option that is missing. Set that option in the `juju config` command above.

**The workflow stays queued.** Check that the workflow uses `runs-on: tutorial`, matching the
configured labels, and that the repository is the one the scale set was registered on.

**Resources are left behind after removing the model.** Teardown does not always complete today, so
the runner virtual machine and its GitHub registration can outlive the model. Removing the `garm`
application on its own can also fail during relation teardown. This is tracked in
[issue #506](https://github.com/canonical/github-runner-operators/issues/506); if that issue is
closed, teardown may already clean up on its own. Delete whatever remains by hand:

```bash
lxc list
lxc delete --force "<instance-name>"
```

Then open the repository's **Settings > Actions > Runners** page and delete the scale set, named
`tutorial-scaleset` followed by a label hash, along with any runner still listed under it.

## Clean up the environment

Remove everything this tutorial created by destroying the model:

```bash
juju destroy-model garm-tutorial --destroy-storage
```

Then check that nothing is left behind, both in LXD and on the repository's
**Settings > Actions > Runners** page:

```bash
lxc list
```

If the virtual machine, a runner, or the scale set is still there, see
[Troubleshooting](#tutorial_troubleshooting).

After removing the runner virtual machines, delete the cached image and its alias. Juju does not
manage this image, and leaving the alias would prevent you from publishing it again on a repeat run:

```bash
lxc image delete garm-runner-24.04
```

If you enabled the LXD HTTPS API and trusted the client certificate only for this tutorial, remove
the trusted certificate and disable the API. `lxc config trust remove` takes a fingerprint rather
than the name given to `lxc config trust add`, so look the fingerprint up first:

```bash
lxc config trust list
lxc config trust remove "<fingerprint>"
lxc config unset core.https_address
```

The GitHub App and the certificates are not managed by Juju, so remove them separately. Delete the
GitHub App from its settings page, delete the downloaded private key, and delete the working
directory with the certificates and keys:

```bash
cd ~
rm -rf ~/garm-tutorial
```

See
[Deleting a GitHub App](https://docs.github.com/en/apps/maintaining-github-apps/deleting-a-github-app)
for details.

For a full teardown of Juju and Canonical Kubernetes, see
[Tear down your test environment](https://canonical.com/juju/docs/juju-cli/3.6/howto/manage-your-juju-deployment/tear-down-your-juju-deployment-local-testing-and-development/).

## Next steps

- Learn how to [configure the LXD provider](../how-to/configure-lxd-provider.md) for a remote LXD
  server, a custom profile, an organization-level scale set, or certificate pinning.
- [Retrieve GARM admin credentials](../how-to/retrieve-garm-credentials.md) to use the GARM API or
  `garm-cli`.
- Learn more about the available [relation endpoints](../reference/charms.md) for the charms,
  including the OpenStack provider, which remains the configurator's default.
