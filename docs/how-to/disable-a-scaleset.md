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

Setting the `enabled` option to `false` makes the `garm` charm hold the scale
set at zero capacity in GARM:

- The scale set's runner counts are set to 0 — `min-idle-runner` and
  `max-runners` both go to zero — while the scale set stays enabled in GARM.
  GARM's listener keeps polling GitHub with a capacity of 0, and that is what
  stops GitHub Actions from routing new jobs to the scale set. A scale set
  simply disabled in GARM closes its message session instead, and GitHub still
  dispatches a fraction of jobs to a scale set with no session; each such job
  waits about five minutes before another scale set with the same labels picks
  it up. See [GARM discussion #999](https://github.com/cloudbase/garm/discussions/999)
  for the routing measurements.
- GARM stops launching new runners for the scale set.
- Idle runners are reaped, because the scale-down target is zero. Runners that
  are mid-job are left to finish.

The scale set's configuration — labels, capacity, image, and registration — is
kept, so re-enabling restores its configured counts, and jobs that were
waiting are delivered again within about a second.

```{note}
Why the scale set stays enabled: zero capacity is the only shape that stops
GitHub routing, and zeroing both runner counts is what the feature asks for.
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
