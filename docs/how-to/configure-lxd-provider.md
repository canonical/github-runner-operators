---
myst:
  html_meta:
    "description lang=en": "How to configure the GARM configurator to use the LXD provider with virtual machine runners."
---

(how_to_configure_LXD_provider)=

# How to configure the LXD provider

Use this guide to configure a ``garm-configurator`` application to create
runners with the GARM LXD provider. GARM runs on Kubernetes and connects to an
external LXD server over HTTPS using mutual TLS. In this revision, LXD runners
are virtual machines only.

```{note}
LXD virtual machine runners require LXD 6.7 or later. The LXD provider uses the
``boot.mode`` instance option, which LXD added for virtual machines in that
release. LXD 5.21 and earlier fail with
``"boot.mode" isn't supported for "virtual-machine"``.
```

```{note}
For RISC-V runners, the LXD server must run on RISC-V hardware. RISC-V has no
stable LXD 6.7 or later release yet; the ``lxd`` snap ships one for RISC-V only
in the ``latest/edge`` and ``6/edge`` channels. Ubuntu images such as
``ubuntu:24.04`` are available for RISC-V from the default ``ubuntu`` remote.
```

## What you'll need

- A ``garm`` application deployed with PostgreSQL. The
  {ref}`deployment tutorial <tutorial_garm>` deploys a local LXD-backed scale
  set. For a remote LXD server, deploy a separate configurator for the new scale
  set rather than reusing the one it configured.
- An LXD server running 6.7 or later, reachable over HTTPS from the Kubernetes
  cluster that runs GARM.
- A GARM ingress URL reachable from runner virtual machines on the LXD server. GARM uses this URL
  for runner callbacks and metadata.
- An existing LXD project and profile for the runners. The built-in ``default``
  project and ``default`` profile are sufficient to start.
- An image available on the LXD server with the GitHub Actions runner cached at
  ``/home/runner/actions-runner``. Stock Ubuntu images do not include the runner;
  the {ref}`deployment tutorial <tutorial_garm>` shows how to build one.
- A GitHub App ID, installation ID, and private key. The GitHub App must be
  installed on the organization or repository that will own the scale set.
- Permission to change Juju configuration and create Juju secrets, and to manage
  the LXD server's configuration and certificate trust store.

Run Juju commands on your workstation in the model that contains GARM. The sections below identify
the commands that run on the remote LXD server. Access that server using your usual administration
method, such as an SSH session.

## Set up a separate configurator

Deploy a configurator for the remote LXD scale set in the same model as GARM:

```bash
juju deploy garm-configurator garm-lxd-configurator --channel latest/edge
```

The commands below use ``garm-lxd-configurator``. This keeps the tutorial's existing local scale
set unchanged.

On your workstation, create a deployment directory for the certificates and keys. Use it for all
workstation commands below. Keep it under your home directory so the strictly confined Juju snap can
read the files:

```bash
mkdir -p ~/garm-lxd-deployment
cd ~/garm-lxd-deployment
```

## Enable the LXD HTTPS API

The provider connects to the LXD API over HTTPS. On the remote LXD server, enable the API:

```bash
lxc config set core.https_address :8443
```

Still on the LXD server, confirm the project and profile exist. Replace ``default`` with the project
you want to use:

```bash
lxc project list
lxc profile list --project default
```

If you use a custom profile, create it on the LXD server before configuring the charm. The
``flavor`` option later refers to this profile by name. For example:

```bash
lxc profile copy default garm-runner --project default
```

## Generate and trust a client certificate

On your workstation, in ``~/garm-lxd-deployment``, generate an ECDSA client certificate and key for
GARM:

```bash
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 \
  -sha256 -days 3650 -nodes \
  -keyout client.key -out client.crt \
  -subj "/CN=garm-configurator" \
  -addext "extendedKeyUsage=clientAuth"
```

LXD uses Go's TLS stack, so it accepts ECDSA as well as RSA client
certificates. ECDSA keys are smaller and are a good default.

Copy ``client.crt`` from your workstation to the LXD server's home directory using your usual
file-transfer method. For example, on the workstation:

```bash
scp client.crt "<lxd-server>:client.crt"
```

In these ``scp`` examples, replace ``<lxd-server>`` with your SSH destination, such as
``ubuntu@lxd.example.com``. Keep ``client.key`` in the workstation's deployment directory for Juju
secret creation.

On the remote LXD server, add the copied certificate to its trust store:

```bash
lxc config trust add --name garm-configurator ~/client.crt
```

The certificate must be trusted before GARM can create instances. LXD
authenticates the client certificate; it does not require the certificate to be
signed by a public CA.

## Get the LXD server certificate

If the LXD server certificate is not signed by a public CA, GARM needs the
server certificate to pin it. The example uses ``jq`` to parse the LXD API
response. On the remote LXD server, save its certificate:

```bash
lxc query /1.0 | jq -r '.environment.certificate' > ~/server.crt
```

Copy ``server.crt`` back to your workstation's deployment directory. For example, run this on the
workstation from ``~/garm-lxd-deployment``:

```bash
scp "<lxd-server>:server.crt" server.crt
```

If the LXD server certificate is signed by a public CA, you can skip this step
and leave the ``lxd-server-certificate`` option unset.

## Create the Juju secrets

On your workstation, in the deployment directory, create the Juju secrets. The client certificate,
client key, LXD server certificate, and GitHub App
private key are passed as Juju secrets. Create them and grant them to the
configurator. Capture the secret URIs printed by ``juju add-secret``. Replace
``github-app.pem`` with the path to your GitHub App private key under your home directory.
The ``value#file`` syntax reads each file without exposing its contents in process arguments:

```bash
CERT=$(juju add-secret garm-lxd-client-cert value#file=client.crt | tail -1)
KEY=$(juju add-secret garm-lxd-client-key value#file=client.key | tail -1)
SRV=$(juju add-secret garm-lxd-server-cert value#file=server.crt | tail -1)
GHKEY=$(juju add-secret garm-github-app-key value#file=github-app.pem | tail -1)

for secret in "$CERT" "$KEY" "$SRV" "$GHKEY"; do
  juju grant-secret "$secret" garm-lxd-configurator
done
```

When the LXD server certificate is publicly trusted, omit the ``SRV`` creation command and its
``"$SRV"`` entry in the secret-grant loop.

## Configure the configurator

```{note}
Stock images currently fail to install the GitHub Actions runner because of
[issue #505](https://github.com/canonical/github-runner-operators/issues/505).
Until it is fixed, use an image with the runner cached at ``/home/runner/actions-runner``.
The {ref}`deployment tutorial <tutorial_garm>` shows how to build one. When the issue is resolved,
check whether a stock image works before following the cached-image workaround.
```

On your workstation, set the LXD provider options and the scale set fields. The following example
creates an organization-level scale set. Use ``repo`` instead of ``org`` for a
repository-level scale set. Set ``lxd-api-url`` to the HTTPS address of the LXD server configured
above:

```bash
juju config garm-lxd-configurator \
  provider-type=lxd \
  lxd-api-url=https://lxd.example.com:8443 \
  lxd-project-name=default \
  lxd-secure-boot=false \
  lxd-client-certificate="$CERT" \
  lxd-client-key="$KEY" \
  lxd-server-certificate="$SRV" \
  github-app-id="<app-id>" \
  github-app-installation-id="<installation-id>" \
  github-app-private-key="$GHKEY" \
  name=garm-lxd-runners \
  flavor=default \
  os-arch=amd64 \
  image=garm-runner-24.04 \
  min-idle-runner=1 \
  max-runner=5 \
  enable-shell=false \
  labels=lxd,ubuntu \
  org="<organization>"
```

If you skipped the server certificate, omit the ``lxd-server-certificate`` line.
The example disables GARM's remote shell so it works with the tutorial's HTTP ingress. Enable the
shell only when GARM uses HTTPS and you need remote shell access.

The options specific to LXD are:

- ``lxd-api-url``: the LXD HTTPS API URL, for example
  ``https://lxd.example.com:8443``.
- ``lxd-project-name``: an existing project. Defaults to ``default``.
- ``lxd-secure-boot``: whether the virtual machines use secure boot.
- ``lxd-client-certificate`` and ``lxd-client-key``: Juju secrets containing
  the trusted client certificate and key.
- ``lxd-server-certificate``: an optional Juju secret containing the LXD server
  certificate for certificate pinning.

The scale set options also apply:

- ``flavor`` is the name of an existing LXD profile in the project. Use
  ``default`` for the built-in profile.
- ``image`` is the alias of an image with the GitHub Actions runner cached at
  ``/home/runner/actions-runner``. The alias must exist on the LXD server. An
  image fingerprint also works.
- ``os-arch`` must match the image architecture: ``amd64``, ``arm64``,
  ``arm``, ``ppc64le``, ``s390x`` or ``riscv64``. RISC-V virtual machines have
  no secure boot firmware, so keep ``lxd-secure-boot`` disabled for
  ``riscv64``.
- ``min-idle-runner`` and ``max-runner`` control the number of runners.

## Integrate the configurator with GARM

```bash
juju integrate garm garm-lxd-configurator
```

GARM reads the relation data, creates the LXD provider, and creates the scale
set. The configurator remains active when the configuration is valid.

## Verify the deployment

Check the application status:

```bash
juju status
```

Wait until both ``garm`` and ``garm-lxd-configurator`` are active. Then, on the remote LXD server,
check the project for the runner instances:

```bash
lxc list --project default
```

Runner instances created by the provider are ``VIRTUAL-MACHINE`` instances and
use the profile named by ``flavor``. The provider tags them with GARM metadata
such as ``user.runner-controller-id`` and ``user.runner-pool-id``.

## Troubleshooting

- ``"boot.mode" isn't supported for "virtual-machine"``: the LXD server is
  older than 6.7. Upgrade LXD before using virtual machine runners.
- ``looking for profile <name>``: the ``flavor`` profile does not exist in the
  configured project. Create the profile or set ``flavor=default``.
- ``x509: certificate signed by unknown authority``: provide the LXD server
  certificate with ``lxd-server-certificate``, or use a server certificate
  signed by a public CA.
- The provider is not created or the scale set is missing: check that the
  client certificate and key secrets were granted to ``garm-lxd-configurator`` and
  that ``provider-type=lxd`` is set.
- Runners start but do not register with GitHub: the runner must reach GARM's
  callback and metadata URLs. Use an ingress address reachable from the LXD
  network, as for the OpenStack provider.

## Security notes

- Treat the client key and the GitHub App private key as sensitive. Store them
  in Juju secrets and grant them only to the configurator.
- Use secure boot (``lxd-secure-boot=true``) when the runner image supports it.
- Restrict access to the LXD API and the GARM ingress to the networks that need
  them.
