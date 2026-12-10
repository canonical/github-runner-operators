---
myst:
  html_meta:
    "description lang=en": "How to disable a runner scale set through the GARM configurator so GitHub Actions stops routing jobs to it."
---

(how_to_disable_a_scaleset)=

# How to disable a runner scale set

Use this guide to stop GitHub Actions from routing new jobs to a runner scale
set without deleting its configuration. Each `garm-configurator` application
owns one scale set.

## What disabling does

Setting the `enabled` option to `false` makes the `garm` charm hold the scale
set at zero capacity in GARM:

- The scale set stays enabled in GARM with both runner counts at zero. Its
  listener keeps polling GitHub with zero capacity. In the [routing experiment](https://github.com/cloudbase/garm/discussions/999),
  GitHub routed 0 of 10 jobs to that scale set, re-routing all of them to an
  alternative set within 3–5 seconds. Disabling it in GARM closed its listener,
  but GitHub still routed 1 of 10 jobs to it, each held about five minutes
  before re-routing.
- GARM stops launching new runners for the scale set.
- Idle runners are reaped, because the scale-down target is zero. Runners that
  are mid-job are left to finish.

The scale set's configuration — labels, capacity, image, and registration — is
kept, so re-enabling restores its configured counts, and jobs that were
waiting are delivered again within about a second.

```{note}
GARM rejects `max-runners=0` on create, so a scale set created while disabled
is created disabled with its configured counts, and the next reconcile moves
it to zero capacity.
```

## Disable a scale set

```bash
juju config garm-configurator enabled=false
```

The configurator republishes its configuration and the `garm` charm converges
on the next reconcile. The configurator unit status names the disabled scale
set, and the scale set in GARM shows both runner counts at 0.

## Re-enable a scale set

```bash
juju config garm-configurator enabled=true
```

GARM restores the scale set's configured counts, and new jobs are routed to it
again.

## Verify

Check the configurator unit status and the scale set in GARM:

```bash
juju status garm-configurator
juju run garm/0 get-credentials   # then inspect the scale set via garm-cli or the GARM API
```

```{note}
Disabling a scale set does not remove it from GARM. To remove the scale set
entirely, remove the `garm-configurator` application or destroy the model; the
`garm` charm then drains and deletes the scale set.
```
