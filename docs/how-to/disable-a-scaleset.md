---
myst:
  html_meta:
    "description lang=en": "How to disable a runner scale set through the GARM configurator so GitHub Actions stops routing jobs to it."
---

(how_to_disable_a_scaleset)=

# How to disable a runner scale set

Use this guide to stop GitHub Actions from routing new jobs to a runner scale
set without deleting its configuration. Each `garm-configurator` application
owns one scale set, so disabling the configurator disables that scale set in
GARM.

## What disabling does

Setting the `enabled` option to `false` makes the `garm` charm disable the
scale set in GARM:

- GitHub Actions stops routing new jobs to the scale set. GARM closes the
  scale set's GitHub message session, which is what GitHub uses to assign jobs.
- GARM stops launching new runners for the scale set.
- Idle runners are reaped down to the configured `min-idle-runner` count (0 by
  default), so a scale set disabled with a nonzero minimum keeps those runners
  standing. Runners that are mid-job are left to finish.

The scale set's configuration — labels, capacity, image, and registration — is
kept, so re-enabling restores it with its configured capacity. The runner
counts held by GARM are not changed by disabling: GARM stops scaling the scale
set up, and its scale-down only reaps idle runners, as above.

## Disable a scale set

```bash
juju config garm-configurator enabled=false
```

The configurator republishes its configuration and the `garm` charm converges
on the next reconcile. The scale set status in GARM shows `enabled: false`.

## Re-enable a scale set

```bash
juju config garm-configurator enabled=true
```

GARM reopens the scale set's GitHub message session, and new jobs are routed to
it again.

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