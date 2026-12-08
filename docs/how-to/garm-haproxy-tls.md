---
myst:
  html_meta:
    "description lang=en": "Put GARM behind HAProxy with TLS termination and restrict its metrics endpoint."
---

(how_to_garm_haproxy_tls)=

# How to put GARM behind HAProxy with TLS termination

```{note}
This guide is for deployments without an existing ingress. GARM requires
the standard ``ingress`` relation interface, so if your Kubernetes model
already has an ingress provider, such as ``traefik-k8s``, integrate GARM
with it directly and skip the HAProxy setup:

    juju integrate garm:ingress traefik-k8s

Make sure that provider terminates TLS, is reachable from the runner
network, and does not expose GARM's ``/metrics`` path. The network restrictions
in {ref}`Keep metrics private <garm_haproxy_keep_metrics_private>` and the
controller URL checks below still apply.
```

GARM serves its API and Prometheus metrics on port 8080. This guide puts the
workload behind the HAProxy charm and terminates client TLS at HAProxy. It also
configures a metrics path rule, but network restrictions are still needed to
protect the metrics endpoint.

The guide uses ``ingress-configurator`` as the adapter between GARM's
``ingress`` relation and HAProxy's ``haproxy-route`` relation. It is also the
place where the ``/metrics`` deny rule is configured.

## Understand the deployment

The GARM charm runs on Kubernetes, while the HAProxy charm is a machine charm.
Use two Juju models when the charms run on their normal substrates:

- **Kubernetes model:** ``garm``, ``postgresql-k8s``, and one or more
  ``garm-configurator`` applications.
- **Machine model:** ``haproxy``, ``ingress-configurator``, and a certificate
  provider.

```{mermaid}
flowchart LR
    subgraph K8s["Kubernetes model"]
        G["garm<br/>API and callbacks"]
        PG[(postgresql-k8s)]
        M["Monitoring"]
    end
    subgraph Machine["Machine model"]
        H["HAProxy<br/>TLS termination"]
        IC["ingress-configurator<br/>route adapter"]
        C["Certificate provider"]
    end
    R["Runner VMs"] -->|HTTPS :443| H
    H -->|HTTP :8080| G
    IC -. configures route .-> H
    C -. issues certificate .-> H
    IC -. cross-model ingress relation .- G
    G --> PG
    M -->|private metrics scrape| G
```

The runner VMs and other clients must trust the CA that signed HAProxy's
certificate. For production, use a certificate signed by a CA trusted by those
clients. The scale sets configured by the GARM charm poll GitHub for jobs and
do not require inbound GitHub webhooks. A separate webhook-based deployment
would also need GitHub to reach its HTTPS webhook endpoint and, with TLS
verification enabled, trust its certificate.

## Prepare the models

This guide assumes that GARM and PostgreSQL are already deployed and that the
GARM configurator is integrated with GARM. Follow the
{ref}`GARM deployment tutorial <tutorial_garm>` first if they are not.

You also need:

- a DNS name, such as ``garm.example.com``, in a zone you can update;
- a Juju controller on a machine cloud for HAProxy;
- network access from the runner VMs and your client to HAProxy on TCP port
  443;
- a firewall or equivalent network control that restricts ingress access to
  trusted clients;
- network access from HAProxy to the GARM Kubernetes unit addresses on TCP port
  8080; the cross-model relation does not establish this network route;
- permission to create a cross-model relation between the two models; and
- a monitoring system in the Kubernetes model if metrics are required.

The examples use the Kubernetes model ``garm``. Create a machine model on your
machine controller, replacing ``<machine-controller>`` with its name, or
switch to an existing machine model:

```bash
juju add-model -c <machine-controller> garm-ingress
```

Replace the model and controller names in the commands below with those used
by your deployment. For example, the linked tutorial uses the model name
``garm-tutorial``.

## Deploy HAProxy and the route adapter

Deploy HAProxy and the adapter in the machine model:

```bash
juju deploy haproxy --channel=3.2/edge --base=ubuntu@26.04
juju deploy ingress-configurator --channel=edge
juju integrate ingress-configurator:haproxy-route haproxy:haproxy-route
```

Choose **one** certificate provider. For development or an isolated test
environment, deploy the self-signed provider:

```bash
juju deploy self-signed-certificates --channel=1/stable
juju integrate haproxy:certificates self-signed-certificates:certificates
```

Alternatively, deploy the manual provider to use a certificate signed by your
CA:

```bash
juju deploy manual-tls-certificates --channel=1/stable
juju integrate haproxy:certificates manual-tls-certificates:certificates
```

After configuring the hostname and connecting GARM below, follow
[Provide certificates](https://charmhub.io/manual-tls-certificates/docs/h-provision-certificates)
to retrieve HAProxy's certificate signing request, have it signed by your CA,
and supply the certificate and CA chain. Do not integrate both providers with
the same HAProxy application.

Set the hostname and deny the metrics path, replacing ``garm.example.com``
with your own name:

```bash
juju config haproxy external-hostname=garm.example.com
juju config ingress-configurator \
  hostname=garm.example.com \
  deny-paths=/metrics
```

HAProxy routes the remaining GARM paths, including metadata, callback, and agent
paths. ``deny-paths`` excludes the literal ``/metrics`` path from that route.

```{warning}
Do not expose GARM's port 8080 directly to networks outside your trusted
environment. The connection from HAProxy to GARM uses HTTP, so protect the
backend network as well.
```

## Configure DNS

Find HAProxy's address in the machine model:

```bash
juju status haproxy
```

Create an A or AAAA record for the configured hostname pointing to the address
that the runner network uses to reach HAProxy. A Juju ``Public address`` can
still be private to your cloud; use a floating IP or load balancer address if
that is the reachable entry point. Follow your DNS provider's instructions to
create the record. To deploy a DNS server with Juju, see
{external+dns-charms:ref}`Your first DNS charm deployment <tutorial_simple_deployment>`.
That tutorial creates a test TXT record; configure an A or AAAA record for
HAProxy instead, and make the DNS server available to the runners.

From a host using the runner network's DNS resolver, check the name:

```bash
getent hosts garm.example.com
```

The result should contain the address that runners use to reach HAProxy. The
name can be private if all clients use a network that can resolve and reach it.

## Connect the GARM model

Offer the adapter's ingress endpoint from the machine model:

```bash
juju offer ingress-configurator:ingress garm-ingress
juju show-offer garm-ingress.garm-ingress
```

The last command shows the offer URL. Switch to the Kubernetes model and
consume it:

```bash
juju switch <garm-controller>:garm
juju consume <controller>:<user>/garm-ingress.garm-ingress garm-ingress
juju integrate garm:ingress garm-ingress:ingress
```

Use the exact offer URL printed by ``juju show-offer``.

If you chose ``manual-tls-certificates``, follow its certificate provisioning
guide linked above now. Then wait for the relation and certificate provider to
settle:

```bash
juju status --watch 5s
```

The GARM application can use its in-cluster service URL while the ingress
relation is absent or not ready. That fallback is HTTP and is not reachable by
runner VMs outside the Kubernetes cluster. Do not treat that fallback as the
production endpoint. Once the relation supplies an external URL, the charm
reconciles GARM's controller URLs again.

## Verify the TLS endpoint

Run the following checks from a host that can resolve and reach the configured
hostname. For a self-signed certificate, first retrieve the CA certificate from
the machine model:

```bash
juju run -m <machine-controller>:garm-ingress \
  self-signed-certificates/leader get-ca-certificate
```

Save the action's ``ca-certificate`` value, including its PEM delimiters, to
``$HOME/garm-ca.pem``. Tell ``curl`` to trust it for the commands in this
session:

```bash
export CURL_CA_BUNDLE="$HOME/garm-ca.pem"
```

If you chose a CA-signed certificate, use the system trust store or set
``CURL_CA_BUNDLE`` to the CA bundle supplied by your certificate provider.
Do not use ``--insecure`` for these checks: it skips certificate validation.

Request the protected controller endpoint without credentials:

```bash
curl -sS -i https://garm.example.com/api/v1/controller-info
```

After GARM has initialized, a ``401`` response with GARM's
``Authentication failed`` message confirms that the request reached its API.
The request must not report a TLS error. If routing fails, check that HAProxy
can reach the GARM unit addresses on port 8080 and inspect the application
statuses in both models.

(garm_haproxy_keep_metrics_private)=

## Keep metrics private

GARM's API and metrics share port 8080. There is no separate GARM metrics port
to expose through HAProxy. Keep the ingress route configured with
``deny-paths=/metrics`` and scrape metrics through the GARM
``metrics-endpoint`` relation from Prometheus or COS in the Kubernetes model.

```{important}
The GARM charm disables authentication on GARM's metrics endpoint. The HAProxy
path rule matches the request path prefix and is not sufficient as the only
security boundary: encoded paths may be interpreted differently by HAProxy and
GARM. Restrict access to the ingress to trusted client networks, and restrict
direct access to GARM to HAProxy and the monitoring system.
```

For example, integrate GARM with the monitoring stack used by the deployment:

```bash
juju integrate garm prometheus-k8s
```

The exact monitoring application and relation name depend on the monitoring
stack. The important properties are:

- the monitoring system can reach the private Kubernetes service;
- TCP port 8080 is not exposed to the Internet; and
- the ingress route excludes the literal ``/metrics`` path.

If an external monitoring system must scrape metrics, give it a separate,
network-restricted path or hostname. Do not remove the deny rule from the
runner endpoint.

Inspect the configured route and ensure no other route exposes the metrics
path:

```bash
juju run -m <machine-controller>:garm-ingress \
  ingress-configurator/leader get-proxied-endpoints
juju run -m <machine-controller>:garm-ingress haproxy/leader get-proxied-endpoints
juju config -m <machine-controller>:garm-ingress ingress-configurator deny-paths
```

Then check that the ingress does not return GARM's Prometheus exposition for
``/metrics`` or an encoded variant:

```bash
curl -sS -i https://garm.example.com/metrics
curl --path-as-is -sS -i 'https://garm.example.com/%6detrics'
```

If either HTTP request returns GARM metrics, the endpoint is exposed. Even if
both requests fail, keep the network restrictions: those checks cannot rule
out every alternate path representation.

## Configure runner trust and inspect controller URLs

For a self-signed certificate, runners must trust the generated CA before they
connect to GARM. The charm does not currently configure GARM's CA bundle. To
set the bundle or check the controller URLs, authenticate to the GARM API.
Otherwise, skip this section.

Obtain the admin credentials using the
{ref}`GARM credentials action <how_to_retrieve_garm_credentials>`. In a Bash
session, enter the credentials when prompted and log in over HTTPS:

```bash
GARM_URL="https://garm.example.com/api/v1"
read -r -p 'GARM username: ' GARM_USERNAME
read -r -s -p 'GARM password: ' GARM_PASSWORD
echo
export GARM_USERNAME GARM_PASSWORD
TOKEN=$(jq -n '{username: env.GARM_USERNAME, password: env.GARM_PASSWORD}' | \
  curl -fsS -X POST -H 'Content-Type: application/json' \
  --data-binary @- "$GARM_URL/auth/login" | jq -er .token)
unset GARM_USERNAME GARM_PASSWORD
```

### Check the controller URLs

Optionally, use the token to check the URLs that GARM advertises:

```bash
curl -fsS -H "Authorization: Bearer $TOKEN" "$GARM_URL/controller" \
  | jq '{metadata_url, callback_url, webhook_url, agent_url, allow_insecure_garm_agent}'
```

After the HAProxy relation is ready, the output should show:

- ``metadata_url``, ``callback_url``, ``webhook_url``, and ``agent_url`` using
  ``https://garm.example.com``; and
- ``allow_insecure_garm_agent`` set to ``false``.

The agent URL is especially important: GARM agents use it for their callback
connection, and the agent's remote shell is disabled when the effective URL is
plain HTTP.

### Set the CA bundle

If you use a self-signed certificate, set the bundle through the GARM API using
the CA file from the TLS check. Otherwise, skip this step:

```bash
jq -Rs '{ca_cert_bundle: @base64}' < "$HOME/garm-ca.pem" | \
  curl -fsS -X PUT -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' --data-binary @- "$GARM_URL/controller" \
  > /dev/null
```

GARM supplies the bundle to newly created runners through their initialization
data. Set the bundle before allowing jobs to create runners, and ensure the
runner image supports installing it. Existing runners need their trust updated
or must be replaced. If the CA changes, update the bundle and runner trust
again.

When finished, remove the token from the shell:

```bash
unset TOKEN
```

## Verify a runner

With a real runner provider and image configured, dispatch a GitHub Actions
workflow to the scale set's label and check that a runner registers and
completes the job. The linked GARM tutorial uses placeholder provider values,
so it cannot perform this runner check without further configuration.
