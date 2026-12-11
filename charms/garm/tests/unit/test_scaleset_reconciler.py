# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Unit tests for the scaleset reconciler."""

import base64
import logging
from datetime import datetime, timedelta, timezone
from typing import NamedTuple

import pytest

from charm_state import RunnerConfig
from garm_api import GarmApiError, GarmConnectionError, GarmNotFoundError, GarmUnauthorizedError
from garm_client.models.template import Template
from runner_template import build_template_data
from scaleset_reconciler import (
    DRAIN_DEADLINE,
    MAX_RUNNER_PREFIX_LENGTH,
    MAX_SCALESET_NAME_LENGTH,
    Handover,
    ScalesetProgress,
    ScalesetReconciler,
    ScalesetSpec,
    _effective_extra_specs,
    runner_prefix,
    target_scaleset_name,
)


class _FakeProvider:
    def __init__(self, name):
        self.name = name


class _FakeTag:
    def __init__(self, name):
        self.name = name


class _FakeScaleset:
    def __init__(
        self,
        name,
        sid=1,
        image="ubuntu-22.04",
        flavor="m1.small",
        max_runners=5,
        min_idle_runners=0,
        github_runner_group=None,
        enable_shell=None,
        extra_specs=None,
        tags=None,
        template_id=None,
        enabled=True,
        updated_at=None,
        runner_prefix=None,
        provider_name="openstack-demo",
    ):
        self.name = name
        self.id = sid
        # What the reconciler hands back so the charm can drop a provider only once no
        # scaleset names it; None models a GARM row that was created without one.
        self.provider_name = provider_name
        self.image = image
        self.flavor = flavor
        self.max_runners = max_runners
        self.min_idle_runners = min_idle_runners
        self.github_runner_group = github_runner_group
        # Like `enabled`, GARM omits this when false, so the client reads back None.
        self.enable_shell = enable_shell
        self.extra_specs = extra_specs or {}
        self.tags = [_FakeTag(t) for t in (tags or [])]
        self.template_id = template_id
        # GARM tags Enabled `omitempty` and has no custom marshaller, so a disabled
        # scaleset arrives with no `enabled` key at all and the generated client reads
        # it back as None — `False` is a shape the API never returns. Model the wire,
        # or the whole retirement half of this suite passes against a fiction.
        self.enabled = True if enabled else None
        # GARM stamps this on every write, so for a retired scaleset it is the
        # moment it was disabled — which is what the drain deadline measures from.
        self.updated_at = updated_at or datetime.now(timezone.utc)
        self.runner_prefix = runner_prefix


class _FakeJob:
    def __init__(self, status, updated_at=None):
        self.status = status
        self.updated_at = updated_at


class _FakeInstance:
    def __init__(
        self,
        name,
        iid="instance-uuid",
        runner_status="idle",
        job_status=None,
        status="running",
        job_updated_at=None,
        updated_at=None,
        provider_fault=None,
    ):
        self.name = name
        self.id = iid
        self.runner_status = runner_status
        self.status = status
        self.updated_at = updated_at
        self.provider_fault = provider_fault
        self.job = _FakeJob(job_status, job_updated_at) if job_status is not None else None


def _fake_instances(names):
    """Build the fake runner instances a scaleset owns.

    Args:
        names: Either a count, for runners whose identity the test does not care
            about, or one name or kwargs dict per runner.

    Returns:
        The fake instances.
    """
    if isinstance(names, int):
        return [_FakeInstance(f"runner-{i}") for i in range(names)]
    return [_FakeInstance(**i) if isinstance(i, dict) else _FakeInstance(i) for i in names]


class FakeGarmClient:
    """In-memory fake for GarmAuthenticatedClient.

    Records each create/update/delete as a tuple in the corresponding list so
    tests can assert on the resulting state rather than on mock call patterns.
    """

    def __init__(
        self,
        providers=None,
        scalesets=None,
        org_id="org-uuid",
        repo_id=None,
        instances=None,
        reject_zero_max_runners=False,
        delete_instance_error=None,
        bypass_delete_error=None,
        update_scaleset_error=None,
        delete_scaleset_error=None,
        list_instances_error=None,
    ):
        self._providers = [_FakeProvider(n) for n in (providers or [])]
        self._scalesets = [
            _FakeScaleset(
                name=ss["name"],
                sid=ss.get("id", 1),
                image=ss.get("image", "ubuntu-22.04"),
                flavor=ss.get("flavor", "m1.small"),
                max_runners=ss.get("max_runners", 5),
                min_idle_runners=ss.get("min_idle_runners", 0),
                github_runner_group=ss.get("github_runner_group", None),
                enable_shell=ss.get("enable_shell", None),
                extra_specs=ss.get("extra_specs", {}),
                tags=ss.get("tags", []),
                template_id=ss.get("template_id", None),
                enabled=ss.get("enabled", True),
                updated_at=ss.get("updated_at", None),
                runner_prefix=ss.get("runner_prefix", None),
                provider_name=ss.get("provider_name", "openstack-demo"),
            )
            for ss in (scalesets or [])
        ]
        self._org_id = org_id
        self._repo_id = repo_id
        # Runners per scaleset id, so a draining scaleset can be modelled. An int
        # stands for that many runners whose identity the test does not care about.
        self._instances = {sid: _fake_instances(names) for sid, names in (instances or {}).items()}
        self.reject_zero_max_runners = reject_zero_max_runners
        self._delete_instance_error = delete_instance_error
        self._bypass_delete_error = bypass_delete_error
        self._update_scaleset_error = update_scaleset_error
        self._delete_scaleset_error = delete_scaleset_error
        self._list_instances_error = list_instances_error
        self.created: list[tuple[str, str, object]] = []
        self.updated: list[tuple[int, object]] = []
        self.deleted: list[int] = []
        self.deleted_instances: list[tuple[str, bool, bool]] = []

    def list_providers(self):
        return self._providers

    def list_scalesets(self):
        return self._scalesets

    def find_org_id(self, _name):
        return self._org_id

    def find_repo_id(self, _name):
        return self._repo_id

    def _created_scaleset(self, params, sid):
        """Model GARM's answer to a create: the scaleset it now holds.

        The reconciler reports the live set after a pass, so it keeps what the API returns
        for a create — a fake that returns None would hide that half of the pass.
        """
        return _FakeScaleset(
            name=params.name,
            sid=sid,
            provider_name=params.provider_name,
            image=params.image,
            flavor=params.flavor,
            max_runners=params.max_runners,
            min_idle_runners=params.min_idle_runners,
            github_runner_group=getattr(params, "github_runner_group", None),
            enable_shell=getattr(params, "enable_shell", None),
            extra_specs=getattr(params, "extra_specs", None) or {},
            tags=getattr(params, "tags", None),
            template_id=getattr(params, "template_id", None),
            runner_prefix=getattr(params, "runner_prefix", None),
            # Model the create flag too, so a scaleset created disabled reads back the
            # way GARM reports it (no `enabled` key).
            enabled=getattr(params, "enabled", True),
        )

    def create_org_scaleset(self, org_id, params):
        self.created.append(("org", org_id, params))
        return self._created_scaleset(params, sid=1000 + len(self.created))

    def create_repo_scaleset(self, repo_id, params):
        self.created.append(("repo", repo_id, params))
        return self._created_scaleset(params, sid=2000 + len(self.created))

    def update_scaleset(self, scaleset_id, params):
        # Models a GARM that rejects max_runners=0 on update. Today's GARM accepts it
        # (measured live: the charm's disable converges to this shape), so this only
        # exercises the stalled-handover path for a GARM that does not.
        if self.reject_zero_max_runners and params.max_runners == 0:
            raise GarmApiError("max_runners must be greater than 0")
        if self._update_scaleset_error is not None:
            raise self._update_scaleset_error
        self.updated.append((scaleset_id, params))

    def delete_scaleset(self, scaleset_id):
        # GARM rejects the delete while it still lists any instance, not only an
        # active one, so the reconciler has to clear them first rather than retry
        # the delete itself into a stuck instance.
        if self._instances.get(scaleset_id):
            raise GarmApiError("scale set still has instances")
        if self._delete_scaleset_error is not None:
            raise self._delete_scaleset_error
        self.deleted.append(scaleset_id)

    def list_scale_set_instances(self, scaleset_id):
        if self._list_instances_error is not None:
            raise self._list_instances_error
        return self._instances.get(scaleset_id, [])

    def delete_instance(self, instance_name, force_remove=False, bypass_gh_unauthorized=False):
        self.deleted_instances.append((instance_name, force_remove, bypass_gh_unauthorized))
        error = (
            self._bypass_delete_error if bypass_gh_unauthorized else self._delete_instance_error
        )
        if error is not None:
            raise error

    # Template stubs: return empty results so the reconciler's template path
    # is a no-op when no runner config is set.
    def list_templates(self, partial_name=None, os_type=None):
        return []

    def get_template(self, template_id):
        return None

    def create_template(self, name, data, description="", os_type="linux") -> object:
        return None

    def update_template(self, template_id, data):
        return None

    def delete_template(self, template_id):
        pass


# The custom runner template of the scaleset `_existing_scaleset()` builds.
_DEFAULT_TEMPLATE_NAME = f"github_linux-{target_scaleset_name('my-scaleset', [])}"


def _spec(
    name="my-scaleset",
    provider_name="openstack-demo",
    image="ubuntu-22.04",
    flavor="m1.small",
    os_arch="amd64",
    min_idle=0,
    max_runners=5,
    entity_type="organization",
    entity_name="my-org",
    labels=None,
    runner_group="",
    enable_shell=False,
    enabled=True,
    pre_install_scripts=None,
    template_id=None,
    runner_config=None,
    image_visibility="",
    security_group="",
):
    return ScalesetSpec(
        name=name,
        provider_name=provider_name,
        image=image,
        flavor=flavor,
        os_arch=os_arch,
        min_idle_runners=min_idle,
        max_runners=max_runners,
        entity_type=entity_type,
        entity_name=entity_name,
        enabled=enabled,
        labels=labels or [],
        runner_group=runner_group,
        enable_shell=enable_shell,
        pre_install_scripts=pre_install_scripts or {},
        template_id=template_id,
        runner_config=runner_config or RunnerConfig(),
        image_visibility=image_visibility,
        security_group=security_group,
    )


def _reconcile(client, desired):
    progress, _ = ScalesetReconciler(client).reconcile(desired)
    return progress


def _reconcile_live(client, desired):
    """Reconcile and return every scaleset GARM holds afterwards."""
    return ScalesetReconciler(client).reconcile(desired)[1]


@pytest.mark.parametrize(
    "entity_type, entity_name, create_key, expected_entity_id",
    [
        ("organization", "my-org", "org", "org-uuid"),
        ("repository", "owner/repo", "repo", "repo-uuid"),
    ],
    ids=["org-entity", "repo-entity"],
)
def test_create_scaleset(entity_type, entity_name, create_key, expected_entity_id):
    """
    arrange: FakeGarmClient with the provider registered and no existing scalesets.
    act: Reconcile a desired spec for an org or repo entity.
    assert: Exactly one scaleset is created under the correct entity; no updates or deletes.
    """
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[],
        org_id="org-uuid" if entity_type == "organization" else None,
        repo_id="repo-uuid" if entity_type == "repository" else None,
    )
    _reconcile(client, [_spec(entity_type=entity_type, entity_name=entity_name)])

    assert len(client.created) == 1
    kind, entity_id, params = client.created[0]
    assert kind == create_key
    assert entity_id == expected_entity_id
    assert params.name == target_scaleset_name("my-scaleset", [])
    assert params.image == "ubuntu-22.04"
    assert params.flavor == "m1.small"
    assert params.enabled is True
    assert client.updated == []
    assert client.deleted == []


@pytest.mark.parametrize(
    "providers, org_id",
    [
        ([], "org-uuid"),
        (["openstack-demo"], None),
    ],
    ids=["provider-missing", "entity-not-registered"],
)
def test_create_deferred_when_dependency_missing(providers, org_id):
    """
    arrange: FakeGarmClient missing either the provider or the entity registration.
    act: Reconcile a desired spec.
    assert: No scaleset is created, updated, or deleted.
    """
    client = FakeGarmClient(providers=providers, scalesets=[], org_id=org_id)
    _reconcile(client, [_spec()])

    assert client.created == []
    assert client.updated == []
    assert client.deleted == []


def _existing_scaleset(**overrides):
    """Build a live scaleset of the current, label-hashed generation.

    Args:
        overrides: Fields to set instead of the defaults. Pass the bare logical name
            to model a scaleset created before label-hashed naming.

    Returns:
        The fake scaleset.
    """
    base = dict(
        # The name the default `_spec()` targets, so a default pairing exercises the
        # current generation rather than the pre-hash unsuffixed shape.
        name=target_scaleset_name("my-scaleset", []),
        id=1,
        image="ubuntu-22.04",
        flavor="m1.small",
        max_runners=5,
        min_idle_runners=0,
        github_runner_group=None,
        extra_specs={},
        tags=[],
        enabled=True,
        runner_prefix="my-scaleset",
    )
    base.update(overrides)
    return base


@pytest.mark.parametrize(
    "changed_field, new_value, spec_kwarg",
    [
        ("image", "ubuntu-24.04", {"image": "ubuntu-24.04"}),
        ("flavor", "m1.large", {"flavor": "m1.large"}),
        ("max_runners", 10, {"max_runners": 10}),
        ("min_idle_runners", 2, {"min_idle": 2}),
        ("template_id", 7, {"template_id": 7}),
    ],
    ids=[
        "image-changed",
        "flavor-changed",
        "max-runners-changed",
        "min-idle-changed",
        "template-id-changed",
    ],
)
def test_update_when_field_changed(changed_field, new_value, spec_kwarg):
    """
    arrange: FakeGarmClient with one existing scaleset whose tracked field differs from spec.
    act: Reconcile a desired spec with the changed field.
    assert: Exactly one update is issued; no creates or deletes.
    """
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[_existing_scaleset()],
    )
    _reconcile(client, [_spec(**spec_kwarg)])

    assert len(client.updated) == 1
    scaleset_id, _ = client.updated[0]
    assert scaleset_id == 1
    assert client.created == []
    assert client.deleted == []


def test_no_update_when_scaleset_unchanged():
    """
    arrange: FakeGarmClient with one existing scaleset that matches the desired spec exactly.
    act: Reconcile with that spec.
    assert: No creates, updates, or deletes are issued.
    """
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[_existing_scaleset()],
    )
    _reconcile(client, [_spec()])

    assert client.created == []
    assert client.updated == []
    assert client.deleted == []


def test_create_names_runners_after_scaleset():
    """
    arrange: FakeGarmClient with the provider registered and no existing scalesets.
    act: Reconcile a desired spec.
    assert: The scaleset is created with its logical name as runner prefix, so runners
        are named after the scaleset rather than GARM's default ``garm-<id>``.
    """
    client = FakeGarmClient(providers=["openstack-demo"], scalesets=[])

    _reconcile(client, [_spec(name="my-scaleset")])

    assert len(client.created) == 1
    _, _, params = client.created[0]
    assert params.runner_prefix == "my-scaleset"


def test_update_renames_runners_of_existing_scaleset():
    """
    arrange: An existing scaleset still on GARM's default runner prefix.
    act: Reconcile the matching desired spec.
    assert: It is updated in place to the scaleset-derived prefix, so scalesets created
        before this change also name new runners after themselves without a recreate.
    """
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[_existing_scaleset(runner_prefix="garm")],
    )

    _reconcile(client, [_spec()])

    assert client.created == []
    assert len(client.updated) == 1
    _, params = client.updated[0]
    assert params.runner_prefix == "my-scaleset"


@pytest.mark.parametrize(
    "logical_name, expected",
    [
        ("my-scaleset", "my-scaleset"),
        ("My_Scale.Set", "my-scale-set"),
        ("--x86__jammy--", "x86-jammy"),
        ("a" * (MAX_RUNNER_PREFIX_LENGTH + 10), "a" * MAX_RUNNER_PREFIX_LENGTH),
        ("a" * (MAX_RUNNER_PREFIX_LENGTH - 1) + "-b", "a" * (MAX_RUNNER_PREFIX_LENGTH - 1)),
        ("___", "garm"),
    ],
    ids=["kept", "sanitised", "trimmed", "truncated", "no-trailing-hyphen", "empty-fallback"],
)
def test_runner_prefix(logical_name, expected):
    """
    arrange: A configured scaleset name.
    act: Derive the runner prefix from it.
    assert: The prefix is a lowercase hostname-safe form of the name, at most
        MAX_RUNNER_PREFIX_LENGTH long so GARM's `<prefix>-<id>` runner name still fits a
        63-character hostname, falling back to GARM's default when nothing usable is left.
    """
    assert runner_prefix(logical_name) == expected


def test_update_when_scaleset_disabled():
    """
    arrange: FakeGarmClient with one existing disabled scaleset that otherwise matches.
    act: Reconcile the desired spec.
    assert: The reconciler enables the scaleset so GARM can spawn runners.
    """
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[_existing_scaleset(enabled=False)],
    )
    _reconcile(client, [_spec()])

    assert len(client.updated) == 1
    _, params = client.updated[0]
    assert params.enabled is True


class _CreateShape(NamedTuple):
    """What one create call must carry: the enabled flag and the runner counts."""

    enabled: bool
    min_idle_runners: int
    max_runners: int


class _UpdateShape(NamedTuple):
    """What one update call must carry: the scaleset it targets, then its new shape."""

    scaleset_id: int
    enabled: bool
    min_idle_runners: int
    max_runners: int


@pytest.mark.parametrize(
    "observed, spec_kwargs, expected_created, expected_updated",
    [
        # GARM rejects max_runners=0 on create, so a scaleset created while disabled
        # carries its configured counts and the enabled flag off — the zero-capacity
        # shape is only reachable on update, which the next row walks through.
        pytest.param(
            [],
            dict(enabled=False),
            [_CreateShape(enabled=False, min_idle_runners=0, max_runners=5)],
            [],
            id="create-carries-configured-counts",
        ),
        # The disabled create reads back with no `enabled` key (GARM omits it); one
        # update moves it to the converged shape: enabled, counts zero.
        pytest.param(
            [_existing_scaleset(enabled=False)],
            dict(enabled=False),
            [],
            [_UpdateShape(scaleset_id=1, enabled=True, min_idle_runners=0, max_runners=0)],
            id="disabled-create-zeroes-on-next-pass",
        ),
        # Switching an enabled scaleset off converges the same way. Disabling works by
        # capacity, not by GARM's flag: a disabled scaleset closes its listener session,
        # and GitHub still dispatches a fraction of jobs to a scaleset with no session —
        # each behind a ~300 s hold — while an enabled one polling at capacity zero is
        # assigned none.
        pytest.param(
            [_existing_scaleset()],
            dict(enabled=False, min_idle=2),
            [],
            [_UpdateShape(scaleset_id=1, enabled=True, min_idle_runners=0, max_runners=0)],
            id="switching-to-disabled-zeroes",
        ),
        # Already at the converged shape — GARM tags the counts `omitempty`, so a
        # zero-capacity scaleset reads back with the keys absent entirely — so no
        # update is issued: a converged disable is a no-op, not a re-zeroing each pass.
        pytest.param(
            [_existing_scaleset(max_runners=None, min_idle_runners=None)],
            dict(enabled=False),
            [],
            [],
            id="converged-disable-is-a-noop",
        ),
    ],
)
def test_a_disabled_spec_converges_to_capacity_zero(
    observed, spec_kwargs, expected_created, expected_updated
):
    """
    arrange: One pass per row: GARM holding the described scaleset state (the first row
        starts from none), reconciled against the disabled spec the row describes.
    act: Reconcile once.
    assert: Every call the pass makes equals exactly the row's expectation — each entry
        a named shape, so a mismatch names the field that drifted — with empty lists
        marking the paths that must not write. Together the rows are the whole disable
        lifecycle: create cannot reach zero capacity, the next pass moves it there,
        switching an enabled scaleset off lands on the same shape, and a converged
        scaleset is left alone. Nothing is ever deleted by a disable.
    """
    client = FakeGarmClient(providers=["openstack-demo"], scalesets=observed)

    _reconcile(client, [_spec(**spec_kwargs)])

    assert [
        _CreateShape(params.enabled, params.min_idle_runners, params.max_runners)
        for _, _, params in client.created
    ] == expected_created
    assert [
        _UpdateShape(scaleset_id, params.enabled, params.min_idle_runners, params.max_runners)
        for scaleset_id, params in client.updated
    ] == expected_updated
    assert client.deleted == []


def test_delete_orphaned_scaleset():
    """
    arrange: FakeGarmClient with an observed scaleset not present in the desired set.
    act: Reconcile with a different desired scaleset name.
    assert: The orphaned scaleset id is in deleted; new scaleset is created.
    """
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[_existing_scaleset(name="stale-scaleset", id=42)],
    )
    _reconcile(client, [_spec(name="new-scaleset")])

    assert client.deleted == [42]


def test_live_scalesets_exclude_the_ones_deleted_in_the_pass():
    """
    arrange: An orphaned scaleset GARM accepts a delete for, and a desired spec whose
        scaleset does not exist yet.
    act: Reconcile.
    assert: The live set is the state after the pass: the deleted orphan drops out and the
        scaleset this pass created is reported, so a caller never has to reason about which
        half of the pass a scaleset came from.
    """
    client = FakeGarmClient(
        providers=["openstack-demo", "retired-provider"],
        scalesets=[
            _existing_scaleset(name="stale-scaleset", id=42, provider_name="retired-provider")
        ],
    )

    live = _reconcile_live(client, [_spec(name="new-scaleset")])

    assert client.deleted == [42]
    assert [scaleset.name for scaleset in live] == [target_scaleset_name("new-scaleset", [])]
    assert live[0].provider_name == "openstack-demo"


def test_live_scalesets_keep_a_scaleset_whose_delete_was_refused():
    """
    arrange: An orphaned scaleset whose delete GARM rejects, because it still owns runners.
    act: Reconcile.
    assert: The scaleset is reported as surviving, so the caller keeps the provider it names:
        GARM still holds it, and a provider dropped while its scaleset survives can never be
        handed back.
    """

    class _DeleteFailingClient(FakeGarmClient):
        def delete_scaleset(self, scaleset_id):
            raise GarmApiError("scaleset still has runners")

    client = _DeleteFailingClient(
        providers=["openstack-demo", "retired-provider"],
        scalesets=[
            _existing_scaleset(name="stale-scaleset", id=42, provider_name="retired-provider")
        ],
    )

    live = _reconcile_live(client, [_spec(name="new-scaleset")])

    # Both are live: the orphan whose delete GARM refused, and the scaleset this pass created.
    assert [scaleset.name for scaleset in live] == [
        target_scaleset_name("new-scaleset", []),
        "stale-scaleset",
    ]
    by_name = {scaleset.name: scaleset for scaleset in live}
    assert by_name["stale-scaleset"].provider_name == "retired-provider"


def test_live_scalesets_are_reported_even_with_no_provider_name():
    """
    arrange: A scaleset GARM holds that names no provider at all.
    act: Reconcile.
    assert: The scaleset is still reported as observed, and the caller decides what an
        unmappable scaleset means — the reconciler states what GARM answered, it does not
        conclude which providers are safe to drop.
    """
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[_existing_scaleset(provider_name=None)],
    )

    live = _reconcile_live(client, [_spec()])

    assert [scaleset.name for scaleset in live] == [_existing_scaleset()["name"]]
    assert live[0].provider_name is None


def test_orphan_template_outlives_a_failed_orphan_delete():
    """
    arrange: An orphaned scaleset with a custom template, whose deletion GARM rejects.
    act: Reconcile a different desired scaleset.
    assert: Its template is kept — the scaleset still exists and its runners were built
        from that template, and the next reconcile's retry still needs it.
    """

    class _DeleteFailingClient(_TemplateTrackingClient):
        def delete_scaleset(self, scaleset_id):
            raise GarmApiError("scaleset still has runners")

    client = _DeleteFailingClient(
        providers=["openstack-demo"],
        scalesets=[_existing_scaleset(name="stale-scaleset", id=42, template_id=2)],
        templates=[
            _SYSTEM_TEMPLATE,
            _FakeTemplate("github_linux-stale-scaleset", tid=2, data=b"x"),
        ],
    )

    _reconcile(client, [_spec(name="new-scaleset")])

    assert client.deleted == []
    assert client.deleted_templates == []


def test_a_connection_error_during_the_orphan_sweep_is_not_reported_as_converged():
    """
    arrange: An orphaned scaleset and a GARM that has become unreachable.
    act: Reconcile a different desired scaleset.
    assert: The error propagates rather than being contained per-scaleset, so the charm
        reports the outage instead of an orphan sweep that appears to have finished.
    """

    class _UnreachableClient(FakeGarmClient):
        def update_scaleset(self, scaleset_id, params):
            raise GarmConnectionError("connection refused")

    client = _UnreachableClient(
        providers=["openstack-demo"],
        scalesets=[_existing_scaleset(name="stale-scaleset", id=42)],
    )

    with pytest.raises(GarmConnectionError):
        _reconcile(client, [_spec(name="new-scaleset")])


def test_an_unauthorized_spec_aborts_before_the_orphan_sweep():
    """
    arrange: An orphaned scaleset owning a runner, and a GARM whose scaleset create is
        rejected as unauthorized — the shape of expired GitHub credentials, which every
        call in the pass depends on.
    act: Reconcile a different desired scaleset.
    assert: The error propagates immediately and the sweep never runs. Contained, it
        would reach the sweep, where each runner's own 401 reads as grounds for the
        GitHub-unauthorized bypass — deleting runners from GARM while leaving them
        registered in GitHub for an operator to remove by hand.
    """

    class _UnauthorizedClient(FakeGarmClient):
        def create_org_scaleset(self, org_id, params):
            raise GarmUnauthorizedError("401 Unauthorized")

    client = _UnauthorizedClient(
        providers=["openstack-demo"],
        scalesets=[_existing_scaleset(name="stale-scaleset", id=42)],
        instances={42: ["runner-1"]},
    )

    with pytest.raises(GarmUnauthorizedError):
        _reconcile(client, [_spec(name="new-scaleset")])

    assert client.deleted_instances == []
    assert client.deleted == []


@pytest.mark.parametrize(
    "error",
    [GarmApiError("500 Server error"), GarmUnauthorizedError("401 Unauthorized")],
    ids=["server-error", "unauthorized"],
)
def test_disable_failure_defers_the_whole_cleanup(error):
    """
    arrange: FakeGarmClient whose update_scaleset (the disable-before-delete call) fails, for an
        orphaned scaleset that still owns a runner.
    act: Reconcile so the scaleset is orphaned.
    assert: Neither the runner nor the scaleset is deleted. GARM rejects the delete of a
        scaleset that is still enabled, so the delete could only 400; and removing the runners
        of a scaleset that is still sized up would just have GARM launch replacements, churning
        instances on every pass instead of draining. Both wait for the next reconcile.
    """
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[_existing_scaleset(name="stale-scaleset", id=42)],
        instances={42: ["runner-1"]},
        update_scaleset_error=error,
    )
    _reconcile(client, [_spec(name="new-scaleset")])

    assert client.deleted_instances == []
    assert client.deleted == []


@pytest.mark.parametrize(
    "status, provider_fault, expected_force",
    [
        ("running", None, False),
        ("error", None, False),
        ("pending_delete", None, False),
        ("pending_delete", b"nova: instance not found", True),
        ("pending_force_delete", b"nova: instance not found", True),
        ("pending_force_delete", None, True),
    ],
    ids=[
        "healthy-runner-not-forced",
        "errored-runner-not-forced",
        "pending-delete-in-flight-not-forced",
        "pending-delete-with-fault-forced",
        "pending-force-delete-with-fault-forced",
        "pending-force-delete-without-fault-stays-forced",
    ],
)
def test_force_remove_only_once_the_provider_has_refused_a_delete(
    status, provider_fault, expected_force
):
    """
    arrange: FakeGarmClient with an orphaned scaleset owning a runner in a given delete state,
        with or without a fault recorded against it by the provider.
    act: Reconcile so the scaleset is orphaned.
    assert: force_remove is set only once a delete has been accepted and the provider reported a
        fault carrying it out. A delete-pending status alone is also what a healthy teardown
        looks like while it runs, and forcing that would turn a retryable failure into an
        instance leaked in the cloud; the recorded fault is what separates the two. A runner
        already parked in the forced-delete status keeps the escalation regardless, since a
        plain delete would downgrade a force already in flight and strand the runner for good.
    """
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[_existing_scaleset(name="stale-scaleset", id=42)],
        instances={42: [{"name": "runner-1", "status": status, "provider_fault": provider_fault}]},
    )
    _reconcile(client, [_spec(name="new-scaleset")])

    assert client.deleted_instances == [("runner-1", expected_force, False)]


def test_delete_orphaned_scaleset_removes_runners_first():
    """
    arrange: FakeGarmClient with an orphaned scaleset that still owns two runners.
    act: Reconcile with a different desired scaleset name.
    assert: Both runners are removed, and no scaleset delete is attempted this pass: GARM only
        unlists a runner once its teardown finishes, so a delete now could only be rejected for
        still owning runners. Neither escalation is used while the plain removal succeeds:
        forcing would leak the cloud instance and the bypass would orphan the runner in GitHub.
    """
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[_existing_scaleset(name="stale-scaleset", id=42)],
        instances={42: ["runner-1", "runner-2"]},
    )
    _reconcile(client, [_spec(name="new-scaleset")])

    assert client.deleted_instances == [
        ("runner-1", False, False),
        ("runner-2", False, False),
    ]
    assert client.deleted == []


def test_drained_scaleset_is_deleted_on_a_later_pass():
    """
    arrange: FakeGarmClient with an orphaned scaleset whose runners GARM has finished tearing
        down, so it lists none.
    act: Reconcile with a different desired scaleset name.
    assert: The scaleset is deleted and no runner delete is issued — the pass that finds the
        scaleset empty is the one that completes the cleanup started by an earlier pass.
    """
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[_existing_scaleset(name="stale-scaleset", id=42)],
        instances={42: []},
    )
    _reconcile(client, [_spec(name="new-scaleset")])

    assert client.deleted_instances == []
    assert client.deleted == [42]


def test_runner_removal_falls_back_to_github_unauthorized_bypass():
    """
    arrange: FakeGarmClient whose plain runner removal fails (expired GitHub credentials).
    act: Reconcile so the scaleset is orphaned.
    assert: The removal is retried with the GitHub Unauthorized bypass, which drops the runner
        from the provider and GARM's database so the scaleset can be deleted once GARM has
        unlisted it — not on this pass, which still sees the runner.
    """
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[_existing_scaleset(name="stale-scaleset", id=42)],
        instances={42: ["runner-1"]},
        delete_instance_error=GarmUnauthorizedError("401 Unauthorized"),
    )
    _reconcile(client, [_spec(name="new-scaleset")])

    assert client.deleted_instances == [
        ("runner-1", False, False),
        ("runner-1", False, True),
    ]
    assert client.deleted == []


def test_runner_removal_failure_does_not_abort_reconcile():
    """
    arrange: FakeGarmClient whose runner removal fails on both attempts.
    act: Reconcile so the scaleset is orphaned.
    assert: The desired scaleset is still created, so one stuck runner cannot block the rest of
        the pass. Its own scaleset delete is skipped rather than sent to be refused, since the
        runner that could not be removed is still listed against it; the next reconcile retries.
    """
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[_existing_scaleset(name="stale-scaleset", id=42)],
        instances={42: ["runner-1"]},
        delete_instance_error=GarmUnauthorizedError("401 Unauthorized"),
        bypass_delete_error=GarmApiError("provider error"),
    )
    _reconcile(client, [_spec(name="new-scaleset")])

    assert client.deleted == []
    assert len(client.created) == 1


@pytest.mark.parametrize(
    "error",
    [
        GarmApiError("500 Server error"),
        GarmConnectionError("connection refused"),
        GarmApiError("400 Bad Request: runner must be in one of the following states"),
    ],
    ids=["server-error", "connection-error", "bad-request"],
)
def test_runner_removal_does_not_bypass_github_on_non_401_errors(error):
    """
    arrange: FakeGarmClient whose runner removal fails with a non-401 error.
    act: Reconcile so the scaleset is orphaned.
    assert: The removal is not retried with the GitHub Unauthorized bypass. A transient GARM
        or provider failure is not an authorization problem, so escalating would orphan a
        runner in GitHub while the credentials are still valid; it is retried next reconcile.
    """
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[_existing_scaleset(name="stale-scaleset", id=42)],
        instances={42: ["runner-1"]},
        delete_instance_error=error,
    )
    _reconcile(client, [_spec(name="new-scaleset")])

    assert client.deleted_instances == [("runner-1", False, False)]


@pytest.mark.parametrize(
    "instance_kwargs",
    [
        {"runner_status": "active"},
        {"runner_status": "idle", "job_status": "in_progress"},
        {"runner_status": "idle", "job_status": "queued"},
    ],
    ids=["active-status", "job-in-progress", "job-queued"],
)
def test_runner_running_a_job_is_left_alone(instance_kwargs):
    """
    arrange: FakeGarmClient with an orphaned scaleset owning a runner that is running a job.
    act: Reconcile so the scaleset is orphaned.
    assert: The runner is not deleted, so the workflow job is not failed mid-run. The scaleset
        stays disabled and is cleaned up on a later pass once the job finishes.
    """
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[_existing_scaleset(name="stale-scaleset", id=42)],
        instances={42: [{"name": "runner-1", **instance_kwargs}]},
    )
    _reconcile(client, [_spec(name="new-scaleset")])

    assert client.deleted_instances == []


@pytest.mark.parametrize(
    "age, expect_removed",
    [
        (timedelta(minutes=30), False),
        (timedelta(hours=8), False),
        (timedelta(days=4, hours=23), False),
        (timedelta(days=6), True),
    ],
    ids=[
        "recent-job-protects",
        "long-running-job-protects",
        "just-under-the-limit-protects",
        "stale-job-frees-runner",
    ],
)
def test_a_job_only_protects_its_runner_while_it_could_still_be_running(age, expect_removed):
    """
    arrange: FakeGarmClient with an orphaned scaleset owning an idle runner whose job record is
        still in progress, last updated a given time ago.
    act: Reconcile so the scaleset is orphaned.
    assert: The job protects its runner only while it is recent enough to describe a live job.
        The bound is the five days GitHub allows a job on a self-hosted runner, not the six
        hours a GitHub-hosted one gets, so a long but legitimate job keeps its runner. GARM only
        reconciles stale queued jobs against GitHub, so past that ceiling a dropped
        completion webhook would otherwise pin the runner as busy forever and strand the
        scaleset — the very failure this cleanup exists to fix.
    """
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[_existing_scaleset(name="stale-scaleset", id=42)],
        instances={
            42: [
                {
                    "name": "runner-1",
                    "runner_status": "idle",
                    "job_status": "in_progress",
                    "job_updated_at": datetime.now(timezone.utc) - age,
                }
            ]
        },
    )
    _reconcile(client, [_spec(name="new-scaleset")])

    assert bool(client.deleted_instances) is expect_removed


@pytest.mark.parametrize(
    "age,expect_removed",
    [
        (timedelta(hours=1), False),
        (timedelta(days=4, hours=23), False),
        (timedelta(days=5, hours=1), True),
    ],
    ids=["recent-protects", "just-under-the-limit-protects", "stale-frees-runner"],
)
def test_an_active_runner_status_only_protects_while_it_could_still_be_running(
    age, expect_removed
):
    """
    arrange: FakeGarmClient with an orphaned scaleset owning a runner GARM still reports as
        active, last written a given time ago and carrying no job record.
    act: Reconcile so the scaleset is orphaned.
    assert: The active status protects its runner on the same five-day bound as a job record.
        It is set and cleared by the same scaleset message stream as the job, so a dropped
        completion strands it the same way, and without the bound the runner would be pinned as
        busy forever — the hole the job bound closes, left open on the other signal.
    """
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[_existing_scaleset(name="stale-scaleset", id=42)],
        instances={
            42: [
                {
                    "name": "runner-1",
                    "runner_status": "active",
                    "updated_at": datetime.now(timezone.utc) - age,
                }
            ]
        },
    )
    _reconcile(client, [_spec(name="new-scaleset")])

    assert bool(client.deleted_instances) is expect_removed


def test_a_stale_active_runner_still_protected_by_a_fresh_job_is_left_alone():
    """
    arrange: FakeGarmClient with an orphaned scaleset owning a runner whose active status is
        past the bound but whose job record was updated moments ago.
    act: Reconcile so the scaleset is orphaned.
    assert: The runner is left in place. Freeing it needs both signals to be stale, so a fresh
        job record still protects a runner whose status write happens to be older.
    """
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[_existing_scaleset(name="stale-scaleset", id=42)],
        instances={
            42: [
                {
                    "name": "runner-1",
                    "runner_status": "active",
                    "updated_at": datetime.now(timezone.utc) - timedelta(days=6),
                    "job_status": "in_progress",
                    "job_updated_at": datetime.now(timezone.utc),
                }
            ]
        },
    )
    _reconcile(client, [_spec(name="new-scaleset")])

    assert client.deleted_instances == []


def test_a_naive_job_timestamp_is_read_as_utc():
    """
    arrange: FakeGarmClient with an orphaned scaleset owning a runner whose in-progress job
        carries a long-stale timestamp with no timezone attached.
    act: Reconcile so the scaleset is orphaned.
    assert: The runner is still freed rather than the cleanup raising on the comparison, so a
        timestamp GARM serialised without an offset cannot break the reconcile.
    """
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[_existing_scaleset(name="stale-scaleset", id=42)],
        instances={
            42: [
                {
                    "name": "runner-1",
                    "runner_status": "idle",
                    "job_status": "in_progress",
                    "job_updated_at": datetime(2020, 1, 1, 12, 0, 0),
                }
            ]
        },
    )
    _reconcile(client, [_spec(name="new-scaleset")])

    assert client.deleted_instances == [("runner-1", False, False)]


@pytest.mark.parametrize(
    "instance_kwargs",
    [
        {"runner_status": "idle"},
        {"runner_status": "idle", "job_status": "completed"},
        {"runner_status": "failed"},
        {"runner_status": None},
        {"runner_status": "idle", "job_status": ""},
        {"runner_status": "idle", "job_status": "some-unrecognised-status"},
    ],
    ids=[
        "idle",
        "job-completed",
        "failed",
        "unknown-status",
        "job-status-empty",
        "job-status-unrecognised",
    ],
)
def test_idle_runner_is_removed(instance_kwargs):
    """
    arrange: FakeGarmClient with an orphaned scaleset owning a runner that holds no live job.
    act: Reconcile so the scaleset is orphaned.
    assert: The runner is removed, so the busy-runner guard does not stall the cleanup for
        runners that are safe to delete. An absent or unrecognised job status frees the runner
        rather than pinning it as busy forever, since GARM's job statuses are a closed set and
        a stale or unhydrated job record would otherwise strand the scaleset.
    """
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[_existing_scaleset(name="stale-scaleset", id=42)],
        instances={42: [{"name": "runner-1", **instance_kwargs}]},
    )
    _reconcile(client, [_spec(name="new-scaleset")])

    assert client.deleted_instances == [("runner-1", False, False)]


@pytest.mark.parametrize(
    "status",
    ["pending_create", "creating", "deleting", "deleted", "stopped", "unknown"],
)
def test_a_runner_garm_would_refuse_to_delete_is_left_alone(status):
    """
    arrange: FakeGarmClient with an orphaned scaleset owning a runner in a status GARM's delete
        endpoint does not accept.
    act: Reconcile so the scaleset is orphaned.
    assert: No delete is issued for it. GARM only accepts a delete for a runner that is running,
        errored or already delete-pending, so asking for one here would 400 on every pass for as
        long as the runner sat in that status; the ones GARM is still creating or already tearing
        down resolve on their own and are picked up by a later reconcile instead.
    """
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[_existing_scaleset(name="stale-scaleset", id=42)],
        instances={42: [{"name": "runner-1", "status": status}]},
    )
    _reconcile(client, [_spec(name="new-scaleset")])

    assert client.deleted_instances == []


@pytest.mark.parametrize(
    "disabled_ago, expected_level",
    [
        (DRAIN_DEADLINE / 2, logging.INFO),
        (DRAIN_DEADLINE * 2, logging.ERROR),
    ],
    ids=["within-deadline", "past-deadline"],
)
def test_a_runner_garm_will_not_delete_is_reported_once_it_is_overdue(
    disabled_ago, expected_level, caplog
):
    """
    arrange: An orphaned scaleset owning a runner in a status GARM's delete endpoint
        rejects, disabled either recently or longer ago than any job can last.
    act: Reconcile so the scaleset is orphaned.
    assert: Still no delete is issued either way — GARM checks the status before it looks
        at force_remove, so there is nothing the charm can escalate to — but past the
        deadline the runner is reported at error level. The status has stopped being one
        that resolves on its own, and the scaleset cannot be deleted while it is listed,
        so this needs an operator rather than another quiet retry.
    """
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[
            # Already disabled by an earlier pass, which is what `updated_at` dates
            # from: GARM skips the write when an update changes nothing, so the
            # repeated disable in `_delete_orphaned` does not push the clock forward.
            _existing_scaleset(
                name="stale-scaleset",
                id=42,
                enabled=False,
                updated_at=datetime.now(timezone.utc) - disabled_ago,
            )
        ],
        instances={42: [{"name": "runner-1", "status": "creating"}]},
    )

    with caplog.at_level(logging.INFO, logger="scaleset_reconciler"):
        _reconcile(client, [_spec(name="new-scaleset")])

    assert client.deleted_instances == []
    assert client.deleted == []
    stuck = [r for r in caplog.records if "runner-1" in r.getMessage()]
    assert [r.levelno for r in stuck] == [expected_level], stuck


@pytest.mark.parametrize(
    "instance_kwargs",
    [
        {"runner_status": "active"},
        {"status": "creating"},
    ],
    ids=["running-a-job", "status-garm-will-not-delete"],
)
def test_a_runner_left_in_place_holds_back_the_scaleset_delete(instance_kwargs):
    """
    arrange: FakeGarmClient with an orphaned scaleset owning a runner the drain deliberately
        leaves alone — one running a job, and one in a status GARM's delete endpoint refuses.
    act: Reconcile so the scaleset is orphaned.
    assert: The scaleset delete is not attempted. GARM refuses to delete a scaleset that still
        owns runners, so sending it would spend an API call and log a warning reading like a
        failure on an outcome the drain chose; the next reconcile retries once the runner goes.
    """
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[_existing_scaleset(name="stale-scaleset", id=42)],
        instances={42: [{"name": "runner-1", **instance_kwargs}]},
    )
    _reconcile(client, [_spec(name="new-scaleset")])

    assert client.deleted_instances == []
    assert client.deleted == []


def test_unnamed_runner_is_skipped():
    """
    arrange: FakeGarmClient with an orphaned scaleset owning a runner that has no name.
    act: Reconcile so the scaleset is orphaned.
    assert: No delete is attempted for the unnamed runner (it cannot be addressed by name), and
        the scaleset delete is skipped too — the runner is still listed against the scaleset, so
        GARM would refuse it.
    """
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[_existing_scaleset(name="stale-scaleset", id=42)],
        instances={42: [{"name": None}]},
    )
    _reconcile(client, [_spec(name="new-scaleset")])

    assert client.deleted_instances == []
    assert client.deleted == []


def test_runner_listing_failure_defers_the_scaleset_delete():
    """
    arrange: FakeGarmClient whose list_scale_set_instances raises.
    act: Reconcile so the scaleset is orphaned.
    assert: Neither a runner delete nor the scaleset delete is attempted, and the reconcile
        completes. An unreadable runner list is no evidence the scaleset is empty, and GARM
        refuses the delete of a scaleset that still owns runners, so the whole cleanup waits
        for a pass that can read the list rather than guessing at it.
    """

    class _ListFailsClient(FakeGarmClient):
        def list_scale_set_instances(self, scaleset_id):
            raise GarmApiError("boom")

    client = _ListFailsClient(
        providers=["openstack-demo"],
        scalesets=[_existing_scaleset(name="stale-scaleset", id=42)],
    )
    _reconcile(client, [_spec(name="new-scaleset")])

    assert client.deleted_instances == []
    assert client.deleted == []
    assert len(client.created) == 1


@pytest.mark.parametrize("bypass_needed", [False, True], ids=["plain", "after-bypass"])
def test_a_runner_that_is_already_gone_is_not_reported_as_deferred(bypass_needed, caplog):
    """
    arrange: FakeGarmClient whose runner removal answers 404, either straight away or on the
        bypass retry that follows an unauthorized rejection.
    act: Reconcile so the scaleset is orphaned.
    assert: Nothing is logged as awaiting a retry. A 404 is the outcome the delete was after,
        so promising to try again would name a runner no later pass can act on.
    """
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[_existing_scaleset(name="stale-scaleset", id=42)],
        instances={42: ["runner-1"]},
        delete_instance_error=(
            GarmUnauthorizedError("401 Unauthorized")
            if bypass_needed
            else GarmNotFoundError("404")
        ),
        bypass_delete_error=GarmNotFoundError("404") if bypass_needed else None,
    )
    with caplog.at_level(logging.WARNING):
        _reconcile(client, [_spec(name="new-scaleset")])

    assert "will retry on next reconcile" not in caplog.text


def test_unnamed_observed_scaleset_is_skipped():
    """
    arrange: FakeGarmClient with one observed scaleset lacking a name.
    act: Reconcile an unrelated desired spec.
    assert: The unnamed observed scaleset is ignored rather than deleted under an empty-name key.
    """
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[_existing_scaleset(name=None, id=42)],
    )
    _reconcile(client, [_spec(name="new-scaleset")])

    assert client.deleted == []


@pytest.mark.parametrize(
    "providers, scalesets, desired, expected_deleted",
    [
        ([], [], [], []),
        ([], [_existing_scaleset()], [_spec(name="my-scaleset")], []),
    ],
    ids=["empty-state", "deferred-spec-preserves-existing"],
)
def test_no_delete(providers, scalesets, desired, expected_deleted):
    """
    arrange: FakeGarmClient in an empty state or with a deferred (no-provider) spec.
    act: Reconcile.
    assert: No scalesets are deleted.
    """
    client = FakeGarmClient(providers=providers, scalesets=scalesets)
    _reconcile(client, desired)

    assert client.deleted == expected_deleted


def test_pre_install_scripts_passed_in_create():
    """
    arrange: FakeGarmClient with provider registered and no existing scalesets.
    act: Reconcile a spec containing pre_install_scripts.
    assert: Created scaleset params include extra_specs with the base64-encoded script
        mapping (GARM's extra_specs field is map[string][]byte on the wire).
    """
    scripts = {"setup.sh": "#!/bin/bash\napt-get update"}
    client = FakeGarmClient(providers=["openstack-demo"], scalesets=[])
    _reconcile(client, [_spec(pre_install_scripts=scripts)])

    assert len(client.created) == 1
    _, _, params = client.created[0]
    assert params.extra_specs == {
        "pre_install_scripts": {
            name: base64.b64encode(content.encode()).decode() for name, content in scripts.items()
        }
    }


def test_aproxy_pre_install_script_injected_when_proxy_configured():
    """
    arrange: A spec with runner_config.runner_http_proxy set and one operator script.
    act: Reconcile a create.
    assert: The created params disable cloud-init package upgrades and carry both the
        operator script and a "00-aproxy" entry (sorts first) whose decoded content
        configures aproxy for the given proxy.
    """

    client = FakeGarmClient(providers=["openstack-demo"], scalesets=[])
    _reconcile(
        client,
        [
            _spec(
                pre_install_scripts={"pre_install.sh": "echo operator-script"},
                runner_config=RunnerConfig(runner_http_proxy="http://squid.internal:3128"),
            )
        ],
    )

    assert len(client.created) == 1
    _, _, params = client.created[0]
    assert params.extra_specs["disable_updates"] is True
    scripts = params.extra_specs["pre_install_scripts"]
    assert set(scripts.keys()) == {"00-aproxy", "pre_install.sh"}
    aproxy_script = base64.b64decode(scripts["00-aproxy"]).decode()
    assert "snap set aproxy proxy=squid.internal:3128" in aproxy_script


def test_no_update_when_extra_specs_already_match_encoded_desired_state():
    """
    arrange: An observed scaleset whose extra_specs already carry the base64-encoded
        aproxy + operator scripts and disable_updates, matching the desired spec.
    act: Reconcile that spec.
    assert: No update is issued.
    """

    proxy = "http://squid.internal:3128"
    spec = _spec(
        pre_install_scripts={"pre_install.sh": "echo operator-script"},
        runner_config=RunnerConfig(runner_http_proxy=proxy),
    )

    extra_specs = _effective_extra_specs(spec)
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[_existing_scaleset(extra_specs=extra_specs)],
    )
    _reconcile(client, [spec])

    assert client.updated == []


def test_update_when_observed_scripts_are_legacy_raw_text():
    """
    arrange: An observed scaleset whose extra_specs carry raw-text (unencoded) script
        values from before base64-encoding was introduced.
    act: Reconcile a spec whose desired scripts are the same content.
    assert: An update is issued (the raw-text value never matches the encoded desired one).
    """

    spec = _spec(
        pre_install_scripts={"pre_install.sh": "echo operator-script"},
        runner_config=RunnerConfig(runner_http_proxy="http://squid.internal:3128"),
    )
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[
            _existing_scaleset(
                extra_specs={
                    "disable_updates": True,
                    "pre_install_scripts": {"pre_install.sh": "echo operator-script"},
                }
            )
        ],
    )
    _reconcile(client, [spec])

    assert len(client.updated) == 1


def test_update_when_disable_updates_missing_but_proxy_configured():
    """
    arrange: An observed scaleset whose extra_specs carry the correctly-encoded scripts
        but lack disable_updates, while the spec configures a proxy.
    act: Reconcile that spec.
    assert: An update is issued to set disable_updates.
    """

    spec = _spec(runner_config=RunnerConfig(runner_http_proxy="http://squid.internal:3128"))
    extra_specs = _effective_extra_specs(spec)
    del extra_specs["disable_updates"]
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[_existing_scaleset(extra_specs=extra_specs)],
    )
    _reconcile(client, [spec])

    assert len(client.updated) == 1


def test_update_clears_extra_specs_with_empty_dict_when_proxy_removed():
    """
    arrange: An observed scaleset carrying aproxy extra_specs, and a desired spec with no
        proxy (and no operator scripts) so the effective extra_specs are empty.
    act: Reconcile that spec.
    assert: The update sends an explicit empty dict — not None, which exclude_none would
        drop, leaving the stale extra_specs (and looping forever).
    """

    stale = _effective_extra_specs(
        _spec(runner_config=RunnerConfig(runner_http_proxy="http://squid.internal:3128"))
    )
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[_existing_scaleset(extra_specs=stale)],
    )
    _reconcile(client, [_spec(runner_config=RunnerConfig())])

    assert len(client.updated) == 1
    _, params = client.updated[0]
    assert params.extra_specs == {}


def test_create_sends_image_visibility_as_an_extra_spec():
    """
    arrange: A spec whose image is private to the provider's project.
    act: Reconcile a create.
    assert: The extra_specs ask the provider to search private images, since it otherwise
        resolves an image name among public images only.
    """
    client = FakeGarmClient(providers=["openstack-demo"], scalesets=[])
    _reconcile(client, [_spec(image_visibility="private")])

    _, _, params = client.created[0]
    assert params.extra_specs == {"image_visibility": "private"}


@pytest.mark.parametrize(
    "observed_extra, desired, expected_extra",
    [
        ({"security_groups": ["sg-old"]}, "sg-runner", {"security_groups": ["sg-runner"]}),
        ({"security_groups": ["sg-runner"]}, "", {}),
    ],
    ids=["changed", "cleared"],
)
def test_update_converges_security_group(observed_extra, desired, expected_extra):
    """
    arrange: An existing scaleset carrying a different security group, or one the spec no
        longer sets.
    act: Reconcile the spec.
    assert: One update brings the extra spec to the desired group, clearing it with an
        explicit empty dict when unset — GARM round-trips the value as sent, so a key it
        rewrote would update the scaleset on every reconcile instead.
    """
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[_existing_scaleset(extra_specs=observed_extra)],
    )
    _reconcile(client, [_spec(security_group=desired)])

    assert len(client.updated) == 1
    _, params = client.updated[0]
    assert params.extra_specs == expected_extra


def test_create_sends_security_group_as_an_extra_spec():
    """
    arrange: A spec naming a security group locked down for runner traffic.
    act: Reconcile a create.
    assert: The group reaches the provider, which attaches it to the runner's port; without
        it runners share the project's default group and can reach each other.
    """
    client = FakeGarmClient(providers=["openstack-demo"], scalesets=[])
    _reconcile(client, [_spec(security_group="sg-runner")])

    _, _, params = client.created[0]
    assert params.extra_specs == {"security_groups": ["sg-runner"]}


@pytest.mark.parametrize(
    "observed_extra, desired, expected_extra",
    [
        ({}, "private", {"image_visibility": "private"}),
        ({"image_visibility": "public"}, "private", {"image_visibility": "private"}),
        ({"image_visibility": "private"}, "", {}),
    ],
    ids=["set", "changed", "cleared"],
)
def test_update_converges_image_visibility(observed_extra, desired, expected_extra):
    """
    arrange: An existing scaleset whose image_visibility differs from the spec's.
    act: Reconcile the spec.
    assert: One update brings the extra_specs to the desired visibility, clearing it with an
        explicit empty dict when the spec no longer sets one.
    """
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[_existing_scaleset(extra_specs=observed_extra)],
    )
    _reconcile(client, [_spec(image_visibility=desired)])

    assert len(client.updated) == 1
    _, params = client.updated[0]
    assert params.extra_specs == expected_extra


def test_no_update_when_image_visibility_already_matches():
    """
    arrange: An existing scaleset already carrying the spec's image_visibility.
    act: Reconcile the spec.
    assert: No update is issued.
    """
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[_existing_scaleset(extra_specs={"image_visibility": "private"})],
    )
    _reconcile(client, [_spec(image_visibility="private")])

    assert client.updated == []


class _FakeTemplate:
    """Minimal fake for the GARM Template model used in template lifecycle tests."""

    def __init__(self, name, tid, data=b"", description=""):
        self.name = name
        self.id = tid
        self.data = list(data) if isinstance(data, bytes) and data else data or None
        self.description = description


class _TemplateTrackingClient(FakeGarmClient):
    """FakeGarmClient variant that tracks template create/update/delete operations."""

    def __init__(self, templates=None, **kwargs):
        super().__init__(**kwargs)
        self._templates = list(templates or [])
        self.created_templates: list[tuple[str, bytes, str]] = []
        self.updated_templates: list[tuple[int, bytes]] = []
        self.deleted_templates: list[int] = []

    def list_templates(self, partial_name=None, os_type=None):
        if partial_name is None:
            return list(self._templates)
        return [t for t in self._templates if t.name and partial_name in t.name]

    def get_template(self, template_id):
        for t in self._templates:
            if t.id == template_id:
                return t
        return None

    def create_template(self, name, data, description="", os_type="linux") -> _FakeTemplate:  # type: ignore[override]
        tid = max((t.id for t in self._templates), default=0) + 1
        template = _FakeTemplate(name, tid, data, description)
        self._templates.append(template)
        self.created_templates.append((name, data, description))
        return template

    def update_template(self, template_id, data):
        for t in self._templates:
            if t.id == template_id:
                t.data = list(data)
                break
        self.updated_templates.append((template_id, data))

    def delete_template(self, template_id):
        self._templates = [t for t in self._templates if t.id != template_id]
        self.deleted_templates.append(template_id)


class _DeleteFailingTemplateClient(_TemplateTrackingClient):
    """TemplateTrackingClient variant whose delete_template raises a GARM API error."""

    def delete_template(self, template_id):
        from garm_api import GarmApiError

        raise GarmApiError(f"delete failed for template {template_id}")


_SYSTEM_TEMPLATE = _FakeTemplate("github_linux", tid=1, data=b"#!/bin/bash\nset -e\necho base\n")


def _spec_with_runner_config(**rc_kwargs):
    """Build a spec with runner_config populated from the given kwargs."""

    return _spec(runner_config=RunnerConfig(**rc_kwargs))


def test_template_created_when_runner_config_set():
    """
    arrange: No existing scalesets or custom templates; system template exists.
    act: Reconcile a spec with runner options (dockerhub_mirror).
    assert: A custom template is created and the scaleset references it via template_id.
    """
    client = _TemplateTrackingClient(
        providers=["openstack-demo"],
        scalesets=[],
        templates=[_SYSTEM_TEMPLATE],
    )
    _reconcile(
        client,
        [_spec_with_runner_config(dockerhub_mirror="https://mirror.example.com")],
    )

    assert len(client.created_templates) == 1
    name, data, _ = client.created_templates[0]
    assert name == f"github_linux-{target_scaleset_name('my-scaleset', [])}"
    assert b"registry-mirrors" in data
    assert len(client.created) == 1
    _, _, params = client.created[0]
    # The created template's id is 2 (system=1, first custom=2)
    assert params.template_id == 2


def test_template_created_when_garm_returns_template_data_as_string():
    """
    arrange: The system template data is returned as a base64 string by the GARM API.
    act: Reconcile a spec with runner options.
    assert: A custom template is created from the decoded script data without hook errors.
    """
    client = _TemplateTrackingClient(
        providers=["openstack-demo"],
        scalesets=[],
        templates=[
            _FakeTemplate(
                "github_linux",
                tid=1,
                data=base64.b64encode(b"#!/bin/bash\nset -e\necho base\n").decode(),
            )
        ],
    )
    _reconcile(
        client,
        [_spec_with_runner_config(dockerhub_mirror="https://mirror.example.com")],
    )

    assert len(client.created_templates) == 1
    _, data, _ = client.created_templates[0]
    assert isinstance(data, bytes)
    assert b"registry-mirrors" in data
    assert b"#!/bin/bash" in data


def test_template_created_from_charmed_template_when_scaleset_references_it():
    """
    arrange: A scaleset references the charm-managed template and runner options are set.
    act: Reconcile the desired spec.
    assert: The custom template is derived from the charmed template rather than the bare system one.
    """

    client = _TemplateTrackingClient(
        providers=["openstack-demo"],
        scalesets=[],
        templates=[
            _SYSTEM_TEMPLATE,
            _FakeTemplate(
                "github_linux_charmed",
                tid=7,
                data=base64.b64encode(b"#!/bin/bash\nset -e\necho charmed-base\n").decode(),
            ),
        ],
    )
    _reconcile(
        client,
        [
            _spec(
                template_id=7,
                runner_config=RunnerConfig(dockerhub_mirror="https://mirror.example.com"),
            )
        ],
    )

    assert len(client.created_templates) == 1
    _, data, _ = client.created_templates[0]
    assert b"echo charmed-base" in data
    assert b"echo base" not in data


def test_template_updated_when_runner_config_changes():
    """
    arrange: A scaleset with an existing custom template.
    act: Reconcile with a changed runner config.
    assert: The custom template is updated (not recreated); the scaleset template_id is unchanged.
    """

    old_config = RunnerConfig(dockerhub_mirror="https://old.example.com")
    custom_template = _FakeTemplate(
        _DEFAULT_TEMPLATE_NAME,
        tid=2,
        data=build_template_data(b"#!/bin/bash\nset -e\necho base\n", old_config),
    )
    client = _TemplateTrackingClient(
        providers=["openstack-demo"],
        scalesets=[_existing_scaleset(template_id=2)],
        templates=[_SYSTEM_TEMPLATE, custom_template],
    )
    _reconcile(
        client,
        [_spec_with_runner_config(dockerhub_mirror="https://new.example.com")],
    )

    assert len(client.updated_templates) == 1
    template_id, data = client.updated_templates[0]
    assert template_id == 2
    assert b"new.example.com" in data
    assert b"old.example.com" not in data
    # Scaleset should not be updated just because template content changed.
    assert client.updated == []


def test_template_detached_when_runner_config_cleared():
    """
    arrange: A scaleset with an existing custom template.
    act: Reconcile with no runner options.
    assert: The scaleset is updated with template_id=0 (detach), and the custom template is deleted.
    """
    client = _TemplateTrackingClient(
        providers=["openstack-demo"],
        scalesets=[_existing_scaleset(template_id=2)],
        templates=[
            _SYSTEM_TEMPLATE,
            _FakeTemplate(_DEFAULT_TEMPLATE_NAME, tid=2, data=b"#!/bin/bash\nset -e\necho x\n"),
        ],
    )
    _reconcile(client, [_spec()])

    assert len(client.updated) == 1
    _, params = client.updated[0]
    assert params.template_id == 0
    assert 2 in client.deleted_templates


def test_template_kept_when_system_template_missing():
    """
    arrange: A scaleset with an existing custom template, but the system template is not listed.
    act: Reconcile with runner options still set.
    assert: The existing custom template is kept (not destroyed); no create/update/delete on templates.
    """
    client = _TemplateTrackingClient(
        providers=["openstack-demo"],
        scalesets=[_existing_scaleset(template_id=2)],
        templates=[
            _FakeTemplate(_DEFAULT_TEMPLATE_NAME, tid=2, data=b"#!/bin/bash\nset -e\necho x\n"),
        ],
    )
    _reconcile(
        client,
        [_spec_with_runner_config(dockerhub_mirror="https://m.example.com")],
    )

    assert client.created_templates == []
    assert client.updated_templates == []
    assert client.deleted_templates == []


def test_template_with_missing_id_is_not_updated():
    """
    arrange: A custom template exists without an id and its rendered content differs.
    act: Reconcile a spec with runner options.
    assert: The reconciler skips the update and falls back to the default template id.
    """
    client = _TemplateTrackingClient(
        providers=["openstack-demo"],
        scalesets=[_existing_scaleset(template_id=2)],
        templates=[
            _SYSTEM_TEMPLATE,
            _FakeTemplate(_DEFAULT_TEMPLATE_NAME, tid=None, data=b"stale"),
        ],
    )
    _reconcile(
        client,
        [_spec_with_runner_config(dockerhub_mirror="https://mirror.example.com")],
    )

    assert client.updated_templates == []
    assert len(client.updated) == 1
    _, params = client.updated[0]
    assert params.template_id == 0


def test_template_bytes_does_not_cache_invalid_placeholder_on_generated_model():
    """
    arrange: A generated Template model whose list response omits data and whose fetched body is still missing.
    act: Read template bytes through the reconciler helper.
    assert: Empty bytes are returned and the Template model is not assigned a non-string placeholder.
    """
    client = _TemplateTrackingClient()
    reconciler = ScalesetReconciler(client)
    listed = Template(id=5, name="github_linux")
    client._templates = [listed]

    assert reconciler._template_bytes(listed) == b""
    assert listed.data is None


def test_delete_custom_template_skips_missing_id_and_api_errors():
    """
    arrange: One custom template has no id and another raises on delete.
    act: Reconcile removal of the associated scalesets.
    assert: Missing-id templates are skipped and delete errors do not abort reconcile.
    """
    missing_id_client = _TemplateTrackingClient(
        templates=[_FakeTemplate("github_linux-stale", tid=None, data=b"x")],
    )
    _reconcile(missing_id_client, [])
    assert missing_id_client.deleted_templates == []

    failing_client = _DeleteFailingTemplateClient(
        templates=[_FakeTemplate("github_linux-stale", tid=7, data=b"x")],
    )
    _reconcile(failing_client, [])


# A label change is applied by replacement (docs/adr/003); "generation" below means
# one live scaleset of a logical spec.
_LABELS_OLD = ["jammy", "x64"]
_LABELS_NEW = ["jammy", "arm64"]
_OLD_NAME = target_scaleset_name("my-scaleset", _LABELS_OLD)
_NEW_NAME = target_scaleset_name("my-scaleset", _LABELS_NEW)


def _generation(labels, **overrides):
    """An existing scaleset named and tagged as the reconciler would have created it."""
    base = _existing_scaleset(
        name=target_scaleset_name("my-scaleset", labels), tags=sorted(labels)
    )
    base.update(overrides)
    return base


def test_create_uses_label_hashed_name():
    """
    arrange: FakeGarmClient with the provider registered and no existing scalesets.
    act: Reconcile a spec carrying labels.
    assert: The scaleset is created under the label-hashed name, so a later label change
        resolves to a different name and can be applied by replacement.
    """
    client = FakeGarmClient(providers=["openstack-demo"], scalesets=[])

    _reconcile(client, [_spec(labels=_LABELS_OLD)])

    assert len(client.created) == 1
    _, _, params = client.created[0]
    assert params.name == _OLD_NAME
    assert params.labels == sorted(_LABELS_OLD)


def test_pre_hash_unsuffixed_scaleset_is_replaced_not_adopted():
    """
    arrange: A scaleset carrying the pre-hash un-suffixed name, with the desired labels
        already applied — the shape a scaleset created before label-hashed naming has.
    act: Reconcile the matching spec.
    assert: A label-hashed replacement is created and the un-suffixed scaleset is deleted
        as an orphan, both in the same pass: only a hash-suffixed name is ever recognised
        as a generation, so there is no adoption path and no separate upgrade step for an
        operator to run.
    """
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[_existing_scaleset(name="my-scaleset", id=1, tags=sorted(_LABELS_OLD))],
    )

    progress = _reconcile(client, [_spec(labels=_LABELS_OLD)])

    assert len(client.created) == 1
    _, _, params = client.created[0]
    assert params.name == _OLD_NAME
    assert client.deleted == [1]
    assert progress == []


def test_label_change_creates_replacement_without_disabling_the_old_one():
    """
    arrange: One live scaleset serving the old labels.
    act: Reconcile a spec whose labels changed.
    assert: The replacement is created and the old scaleset is left enabled, so jobs keep
        being served until the replacement actually exists.
    """
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[_generation(_LABELS_OLD, id=1)],
    )

    progress = _reconcile(client, [_spec(labels=_LABELS_NEW)])

    assert len(client.created) == 1
    _, _, params = client.created[0]
    assert params.name == _NEW_NAME
    assert client.updated == []
    assert client.deleted == []
    assert progress == [ScalesetProgress("my-scaleset", _OLD_NAME, _NEW_NAME, 0, Handover.PENDING)]


def test_cutover_zeroes_the_old_scalesets_capacity():
    """
    arrange: Both generations live, the replacement already enabled.
    act: Reconcile.
    assert: Only the old scaleset is moved to capacity zero — it stays enabled, so its
        listener keeps polling at capacity zero and GitHub routes it no jobs while the
        replacement serves the shared labels. Disabling it instead would close the
        listener, and GitHub keeps dispatching a fraction of jobs to a scaleset with no
        listener — including to a busy predecessor's registered runner.
    """
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[_generation(_LABELS_OLD, id=1), _generation(_LABELS_NEW, id=2)],
        instances={1: 3},
    )

    progress = _reconcile(client, [_spec(labels=_LABELS_NEW)])

    assert client.created == []
    assert client.deleted == []
    assert len(client.updated) == 1
    scaleset_id, params = client.updated[0]
    assert scaleset_id == 1
    assert params.enabled is True
    assert params.min_idle_runners == 0
    assert params.max_runners == 0
    assert progress == [ScalesetProgress("my-scaleset", _OLD_NAME, _NEW_NAME, 3)]


def test_a_refused_zero_update_is_reported_as_a_stalled_handover():
    """
    arrange: Both generations live and a hypothetical GARM refuses max_runners=0 on
        update, which today's GARM accepts.
    act: Reconcile.
    assert: The stalled hand-over is reported rather than a drain: the predecessor keeps
        its configured counts and its enabled listener, because a zeroing that did not
        land has stopped nothing — disabling it instead would only trade a stalled
        changeover for the assignment leak the capacity-zero shape exists to avoid.
    """
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[_generation(_LABELS_OLD, id=1), _generation(_LABELS_NEW, id=2)],
        reject_zero_max_runners=True,
    )

    progress = _reconcile(client, [_spec(labels=_LABELS_NEW)])

    assert client.updated == []
    assert progress == [ScalesetProgress("my-scaleset", _OLD_NAME, _NEW_NAME, 0, Handover.FAILED)]


def test_a_refused_cutover_is_not_reported_as_a_drain():
    """
    arrange: Both generations live, and GARM refuses the update that would zero the old
        one.
    act: Reconcile.
    assert: The stalled hand-over is reported instead of a runner count: the predecessor
        is still enabled, so nothing is draining and a plausible "draining N runners"
        would hide a changeover that is not advancing (and is running both generations'
        idle runners meanwhile).
    """
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[_generation(_LABELS_OLD, id=1), _generation(_LABELS_NEW, id=2)],
        instances={1: 3},
        update_scaleset_error=GarmApiError("scaleset is locked"),
    )

    progress = _reconcile(client, [_spec(labels=_LABELS_NEW)])

    assert progress == [ScalesetProgress("my-scaleset", _OLD_NAME, _NEW_NAME, 0, Handover.FAILED)]


def test_a_busy_predecessor_drains_at_zero_capacity_before_it_is_disabled_and_deleted():
    """
    arrange: A label change lands while the predecessor is mid-job, walked through as
        three passes of one changeover: the predecessor enabled at its configured counts
        with a busy runner; then zeroed — GARM omits the counts, so they read back
        absent — with the busy runner still listed; then empty.
    act: Reconcile the newest spec on each pass.
    assert: The first pass zeroes the predecessor's capacity instead of disabling it, so
        its listener stays up advertising capacity zero and GitHub assigns the drain no
        new jobs — an enabled=false predecessor would stay registered with no listener,
        and GitHub keeps dispatching a fraction of jobs to it, new work included. Nothing
        is deleted while the runner remains, so its job is never cut short, and only once
        it is gone is the predecessor disabled — closing its session for good — and
        deleted.
    """
    desired = [_spec(labels=_LABELS_NEW)]
    # The predecessor as GARM reports it after the zeroing: still enabled, counts gone.
    zeroed = _generation(_LABELS_OLD, id=1, max_runners=None, min_idle_runners=None)
    busy_runner = [{"name": "runner-0", "runner_status": "active"}]

    # Pass 1: the zeroing replaces what a disable would have been.
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[_generation(_LABELS_OLD, id=1), _generation(_LABELS_NEW, id=2)],
        instances={1: busy_runner},
    )
    progress = _reconcile(client, desired)
    assert client.created == []
    assert [(scaleset_id, params.enabled) for scaleset_id, params in client.updated] == [(1, True)]
    _, params = client.updated[0]
    assert (params.min_idle_runners, params.max_runners) == (0, 0)
    assert client.deleted == []
    assert progress == [ScalesetProgress("my-scaleset", _OLD_NAME, _NEW_NAME, 1)]

    # Pass 2: the zeroing took and the busy runner is still draining — no re-zeroing,
    # no disable, no delete: the job finishes undisturbed.
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[zeroed, _generation(_LABELS_NEW, id=2)],
        instances={1: busy_runner},
    )
    progress = _reconcile(client, desired)
    assert client.updated == []
    assert client.deleted == []
    assert progress == [ScalesetProgress("my-scaleset", _OLD_NAME, _NEW_NAME, 1)]

    # Pass 3: the runner finished and was reaped; only now is the predecessor disabled
    # and deleted.
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[zeroed, _generation(_LABELS_NEW, id=2)],
        instances={1: []},
    )
    progress = _reconcile(client, desired)
    assert [(scaleset_id, params.enabled) for scaleset_id, params in client.updated] == [
        (1, False)
    ]
    assert client.deleted == [1]
    assert progress == []


def test_draining_scaleset_is_not_deleted_while_runners_remain():
    """
    arrange: The old generation is already disabled and still has runners.
    act: Reconcile.
    assert: It is not deleted, so jobs already running on it can finish; the remaining
        count is reported so the charm can show progress.
    """
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[
            _generation(_LABELS_OLD, id=1, enabled=False),
            _generation(_LABELS_NEW, id=2),
        ],
        instances={1: 2},
    )

    progress = _reconcile(client, [_spec(labels=_LABELS_NEW)])

    assert client.deleted == []
    assert progress == [ScalesetProgress("my-scaleset", _OLD_NAME, _NEW_NAME, 2)]


def test_drained_scaleset_is_deleted_with_its_template():
    """
    arrange: The old generation is disabled with no runners left, and owns a template.
    act: Reconcile.
    assert: Both the scaleset and its template are deleted and nothing is left draining,
        so no idle scaleset lingers on GitHub.
    """
    client = _TemplateTrackingClient(
        providers=["openstack-demo"],
        scalesets=[
            _generation(_LABELS_OLD, id=1, enabled=False, template_id=2),
            _generation(_LABELS_NEW, id=2),
        ],
        templates=[_SYSTEM_TEMPLATE, _FakeTemplate(f"github_linux-{_OLD_NAME}", tid=2, data=b"x")],
    )

    progress = _reconcile(client, [_spec(labels=_LABELS_NEW)])

    assert client.deleted == [1]
    assert client.deleted_templates == [2]
    assert progress == []


def test_retiring_generation_is_not_treated_as_an_orphan():
    """
    arrange: Both generations live while the spec still exists.
    act: Reconcile.
    assert: The old generation is zeroed rather than deleted outright — the orphan pass
        must not shortcut the drain and kill runners mid-job.
    """
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[_generation(_LABELS_OLD, id=1), _generation(_LABELS_NEW, id=2)],
        instances={1: 1},
    )

    _reconcile(client, [_spec(labels=_LABELS_NEW)])

    assert client.deleted == []


def test_every_generation_is_deleted_when_the_spec_is_removed():
    """
    arrange: Two generations live and no desired specs at all.
    act: Reconcile.
    assert: Both are disabled and deleted — removing the relation must not leave a
        generation behind.
    """
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[_generation(_LABELS_OLD, id=1), _generation(_LABELS_NEW, id=2)],
    )

    _reconcile(client, [])

    assert sorted(client.deleted) == [1, 2]


def test_label_revert_re_adopts_the_draining_scaleset():
    """
    arrange: The old generation is disabled and draining, the new one is live.
    act: Reconcile a spec whose labels are reverted to the old ones.
    assert: The disabled scaleset is re-enabled and no third scaleset is created — its
        name is again the target name, so it is simply adopted back.
    """
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[
            _generation(_LABELS_OLD, id=1, enabled=False),
            _generation(_LABELS_NEW, id=2),
        ],
    )

    _reconcile(client, [_spec(labels=_LABELS_OLD)])

    assert client.created == []
    scaleset_id, params = client.updated[0]
    assert scaleset_id == 1
    assert params.enabled is True


def test_a_replacement_enabled_this_pass_does_not_retire_its_predecessor_yet():
    """
    arrange: A label revert onto a disabled predecessor, so this pass re-enables the
        scaleset that is about to take over.
    act: Reconcile.
    assert: The other generation is left enabled and reported as a pending hand-over,
        not retired. GARM restarts a listener asynchronously, so a scaleset enabled in
        this same pass has no GitHub message session yet; retiring the generation still
        serving the shared labels would leave them unserved until it comes up. The wait
        costs one reconcile and is the point of reading the pre-pass snapshot — see
        `predecessor_can_retire`.
    """
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[
            _generation(_LABELS_OLD, id=1, enabled=False),
            _generation(_LABELS_NEW, id=2),
        ],
    )

    progress = _reconcile(client, [_spec(labels=_LABELS_OLD)])

    assert [scaleset_id for scaleset_id, _ in client.updated] == [1]
    assert progress == [ScalesetProgress("my-scaleset", _NEW_NAME, _OLD_NAME, 0, Handover.PENDING)]


def test_a_disabled_replacement_lets_the_predecessor_retire_at_once():
    """
    arrange: One live generation serving the old labels, and a spec that now asks for the
        new labels and a disabled scaleset.
    act: Reconcile.
    assert: The disabled replacement is created and the predecessor is zeroed in the same
        pass: a disabled replacement never accepts jobs either way, so there are no
        shared labels to hand over, and the zeroed predecessor stops taking assignments
        while its two runners drain.
    """
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[_generation(_LABELS_OLD, id=1)],
        instances={1: 2},
    )

    progress = _reconcile(client, [_spec(labels=_LABELS_NEW, enabled=False)])

    assert len(client.created) == 1
    _, _, params = client.created[0]
    assert params.name == _NEW_NAME
    assert params.enabled is False
    # The predecessor is retired rather than left serving: the hand-over wait does
    # not apply to a replacement that never serves. Retirement is the capacity-zero
    # shape, not GARM's enabled flag — the listener stays up at capacity zero.
    assert [(scaleset_id, params.enabled) for scaleset_id, params in client.updated] == [(1, True)]
    _, params = client.updated[0]
    assert (params.min_idle_runners, params.max_runners) == (0, 0)
    assert progress == [ScalesetProgress("my-scaleset", _OLD_NAME, _NEW_NAME, 2)]


def test_two_label_changes_retire_both_older_generations():
    """
    arrange: Three generations live: two superseded ones and the current one.
    act: Reconcile the spec for the newest labels.
    assert: Both older generations are zeroed independently — a second label change
        mid-drain must not strand the first one.
    """
    labels_newest = ["jammy", "s390x"]
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[
            _generation(_LABELS_OLD, id=1),
            _generation(_LABELS_NEW, id=2),
            _generation(labels_newest, id=3),
        ],
        instances={1: 1, 2: 1},
    )

    progress = _reconcile(client, [_spec(labels=labels_newest)])

    assert sorted(scaleset_id for scaleset_id, _ in client.updated) == [1, 2]
    assert all(params.enabled is True for _, params in client.updated)
    assert all(
        (params.min_idle_runners, params.max_runners) == (0, 0) for _, params in client.updated
    )
    assert len(progress) == 2


def test_a_similarly_named_scaleset_is_not_claimed_as_a_generation():
    """
    arrange: Two specs whose names differ only by something that looks like a hash suffix.
    act: Reconcile both.
    assert: Neither scaleset is disabled or deleted, so one spec cannot retire the other's
        scaleset just because the names overlap.
    """
    sibling = "my-scaleset-1a2b3c4d"
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[
            _existing_scaleset(name=target_scaleset_name("my-scaleset", []), id=1),
            _existing_scaleset(name=target_scaleset_name(sibling, []), id=2),
        ],
    )

    progress = _reconcile(client, [_spec(), _spec(name=sibling)])

    assert client.created == []
    assert client.deleted == []
    assert progress == []


def test_unexpected_labels_do_not_freeze_the_other_fields():
    """
    arrange: The target-named scaleset exists but carries labels that don't match the spec
        (GARM normalised the tags, a hash collision, or a hand-edited scaleset), and its
        image is stale.
    act: Reconcile a spec that needs an image update.
    assert: The image is still updated — labels cannot be fixed by an update, so refusing
        to update would freeze every unrelated field for as long as the mismatch lasts.
    """
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[
            _existing_scaleset(
                name=target_scaleset_name("my-scaleset", _LABELS_NEW),
                tags=["something", "else"],
                image="ubuntu-20.04",
            )
        ],
    )

    _reconcile(client, [_spec(labels=_LABELS_NEW)])

    assert len(client.updated) == 1
    assert client.updated[0][1].image == "ubuntu-22.04"


def test_long_names_sharing_a_prefix_get_distinct_scalesets():
    """
    arrange: Two specs whose names are too long for a scaleset name and share a prefix,
        with identical labels.
    act: Reconcile both.
    assert: Two scalesets are created under distinct names — truncating to a shared prefix
        would collapse them onto one scaleset that both specs then fight over.
    """
    prefix = "a" * MAX_SCALESET_NAME_LENGTH
    client = FakeGarmClient(providers=["openstack-demo"], scalesets=[])

    _reconcile(client, [_spec(name=f"{prefix}-one"), _spec(name=f"{prefix}-two")])

    created_names = [params.name for _, _, params in client.created]
    assert len(set(created_names)) == 2
    assert all(len(name) <= MAX_SCALESET_NAME_LENGTH for name in created_names)


def test_drained_scaleset_survives_an_unreadable_runner_count():
    """
    arrange: The old generation is disabled and its instance listing fails.
    act: Reconcile.
    assert: It is not deleted — an unknown runner count must never be mistaken for a
        drained scaleset and take live runners down with it.
    """
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[
            _generation(_LABELS_OLD, id=1, enabled=False),
            _generation(_LABELS_NEW, id=2),
        ],
        list_instances_error=GarmApiError("boom"),
    )

    progress = _reconcile(client, [_spec(labels=_LABELS_NEW)])

    assert client.deleted == []
    assert progress == [ScalesetProgress("my-scaleset", _OLD_NAME, _NEW_NAME, 1)]


def test_a_refused_scaleset_delete_keeps_its_template_and_reports_unfinished():
    """
    arrange: The old generation is drained but GARM rejects its deletion.
    act: Reconcile.
    assert: It is still reported as in flight — a scaleset GARM refused to delete is
        still on GitHub, so reporting the charm as converged would hide it — and its
        template is kept, because deleting the template of a scaleset that still exists
        would strip the runner config the next delete attempt still relies on.
    """
    client = _TemplateTrackingClient(
        providers=["openstack-demo"],
        scalesets=[
            _generation(_LABELS_OLD, id=1, enabled=False, template_id=2),
            _generation(_LABELS_NEW, id=2),
        ],
        templates=[_SYSTEM_TEMPLATE, _FakeTemplate(f"github_linux-{_OLD_NAME}", tid=2, data=b"x")],
        delete_scaleset_error=GarmApiError("scaleset still has runners"),
    )

    progress = _reconcile(client, [_spec(labels=_LABELS_NEW)])

    assert client.deleted == []
    assert client.deleted_templates == []
    assert progress == [ScalesetProgress("my-scaleset", _OLD_NAME, _NEW_NAME, 0)]


def test_a_refused_disable_on_drained_predecessor_defers_delete_and_reports_unfinished():
    """
    arrange: The old generation is drained at capacity zero, but GARM rejects disabling it.
    act: Reconcile.
    assert: The scaleset is not deleted — GARM rejects the delete of an enabled scaleset,
        so attempting delete would fail; the unfinished changeover is reported so the
        charm status does not claim convergence while the scaleset still exists.
    """
    zeroed = _generation(_LABELS_OLD, id=1, max_runners=None, min_idle_runners=None, template_id=2)
    client = _TemplateTrackingClient(
        providers=["openstack-demo"],
        scalesets=[zeroed, _generation(_LABELS_NEW, id=2)],
        templates=[_SYSTEM_TEMPLATE, _FakeTemplate(f"github_linux-{_OLD_NAME}", tid=2, data=b"x")],
        instances={1: []},
        update_scaleset_error=GarmApiError("scaleset is locked"),
    )

    progress = _reconcile(client, [_spec(labels=_LABELS_NEW)])

    assert client.deleted == []
    assert client.deleted_templates == []
    assert progress == [ScalesetProgress("my-scaleset", _OLD_NAME, _NEW_NAME, 0)]


def test_drain_past_the_deadline_removes_the_remaining_runner_directly():
    """
    arrange: The old generation was zeroed longer ago than any job can run, and still
        reports a runner (one GARM's own scale-down reaper never cleared).
    act: Reconcile.
    assert: The runner is handed a normal delete rather than the scaleset delete being
        retried directly — GARM rejects a scale set delete while it still lists any
        instance, not only an active one, so retrying the delete alone could never clear
        a stuck one. The scaleset stays reported as in flight until removal completes.
    """
    long_ago = datetime.now(timezone.utc) - DRAIN_DEADLINE * 2
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[
            _generation(
                _LABELS_OLD, id=1, max_runners=None, min_idle_runners=None, updated_at=long_ago
            ),
            _generation(_LABELS_NEW, id=2),
        ],
        instances={1: 1},
    )

    progress = _reconcile(client, [_spec(labels=_LABELS_NEW)])

    assert client.deleted_instances == [("runner-0", False, False)]
    assert client.deleted == []
    assert progress == [ScalesetProgress("my-scaleset", _OLD_NAME, _NEW_NAME, 1)]


def test_drain_past_the_deadline_deletes_the_scaleset_once_removal_completes():
    """
    arrange: The old generation was zeroed longer ago than any job can run, and GARM
        has finished tearing down its last runner (asynchronously, after an earlier
        reconcile's removal request), so it now lists no instances.
    act: Reconcile.
    assert: The scaleset is disabled and both it and its template are deleted — GARM
        accepts the delete once it is disabled and lists no instances, closing the
        cleanup/retry sequence the deadline started.
    """
    long_ago = datetime.now(timezone.utc) - DRAIN_DEADLINE * 2
    client = _TemplateTrackingClient(
        providers=["openstack-demo"],
        scalesets=[
            _generation(
                _LABELS_OLD,
                id=1,
                max_runners=None,
                min_idle_runners=None,
                updated_at=long_ago,
                template_id=2,
            ),
            _generation(_LABELS_NEW, id=2),
        ],
        templates=[_SYSTEM_TEMPLATE, _FakeTemplate(f"github_linux-{_OLD_NAME}", tid=2, data=b"x")],
        instances={1: []},
    )

    progress = _reconcile(client, [_spec(labels=_LABELS_NEW)])

    assert [(scaleset_id, params.enabled) for scaleset_id, params in client.updated] == [
        (1, False)
    ]
    assert client.deleted == [1]
    assert client.deleted_templates == [2]
    assert progress == []


def test_drain_past_the_deadline_still_leaves_a_running_job_alone():
    """
    arrange: The old generation was zeroed longer ago than any job can run, but still
        reports a runner GARM's job-status stream marks as running one.
    act: Reconcile.
    assert: Direct removal past the deadline reuses the same job protection as the
        orphan sweep, so a genuinely running job is not cut short just because the
        scaleset around it has been draining a long time.
    """
    long_ago = datetime.now(timezone.utc) - DRAIN_DEADLINE * 2
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[
            _generation(
                _LABELS_OLD, id=1, max_runners=None, min_idle_runners=None, updated_at=long_ago
            ),
            _generation(_LABELS_NEW, id=2),
        ],
        instances={1: [{"name": "runner-1", "runner_status": "active"}]},
    )

    progress = _reconcile(client, [_spec(labels=_LABELS_NEW)])

    assert client.deleted_instances == []
    assert client.deleted == []
    assert progress == [ScalesetProgress("my-scaleset", _OLD_NAME, _NEW_NAME, 1)]


def test_drain_within_the_deadline_still_waits_for_the_runners():
    """
    arrange: The old generation was zeroed recently and still has a runner.
    act: Reconcile.
    assert: It is not deleted — the deadline is a backstop for stuck instances, and must
        not shorten a normal drain and cut a running job short.
    """
    recently = datetime.now(timezone.utc) - DRAIN_DEADLINE / 2
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[
            _generation(
                _LABELS_OLD, id=1, max_runners=None, min_idle_runners=None, updated_at=recently
            ),
            _generation(_LABELS_NEW, id=2),
        ],
        instances={1: 1},
    )

    progress = _reconcile(client, [_spec(labels=_LABELS_NEW)])

    assert client.deleted == []
    assert progress == [ScalesetProgress("my-scaleset", _OLD_NAME, _NEW_NAME, 1)]


@pytest.mark.parametrize(
    "updated_at, expect_removal_attempted",
    [
        (None, False),
        # Naive, and far enough back that no timezone offset can bring it inside the
        # deadline — the point is that it is read as a timestamp at all, not crashed on.
        (datetime.now() - timedelta(days=30), True),
    ],
    ids=["no-timestamp", "naive-timestamp"],
)
def test_drain_deadline_handles_an_unusable_timestamp(updated_at, expect_removal_attempted):
    """
    arrange: The old generation is draining and GARM reports no update timestamp, or a
        naive one (no timezone).
    act: Reconcile.
    assert: Neither crashes: a missing timestamp keeps waiting rather than reading as an
        expired deadline, and a naive one is read as UTC and, once past the deadline,
        drives the same direct runner removal as a normal expired deadline.
    """
    client = FakeGarmClient(
        providers=["openstack-demo"],
        scalesets=[
            _generation(_LABELS_OLD, id=1, max_runners=None, min_idle_runners=None),
            _generation(_LABELS_NEW, id=2),
        ],
        instances={1: 1},
    )
    client._scalesets[0].updated_at = updated_at

    _reconcile(client, [_spec(labels=_LABELS_NEW)])

    assert client.deleted == []
    assert bool(client.deleted_instances) is expect_removal_attempted


def test_a_failing_spec_does_not_wedge_the_others():
    """
    arrange: Two specs, the first of which GARM refuses to create.
    act: Reconcile.
    assert: The second is still created and the failure is re-raised, so one bad spec
        cannot freeze every other scaleset while the charm still reports the sync failed.
    """

    class _FirstCreateFailsClient(FakeGarmClient):
        def create_org_scaleset(self, org_id, params):
            if params.name.startswith("bad-"):
                raise GarmApiError("labels rejected")
            super().create_org_scaleset(org_id, params)

    client = _FirstCreateFailsClient(providers=["openstack-demo"], scalesets=[])

    with pytest.raises(GarmApiError):
        _reconcile(client, [_spec(name="bad-scaleset"), _spec(name="good-scaleset")])

    assert [params.name for _, _, params in client.created] == [
        target_scaleset_name("good-scaleset", [])
    ]


def test_a_failing_spec_does_not_hand_its_scalesets_to_the_orphan_pass():
    """
    arrange: A spec whose update GARM rejects, with its scaleset already live.
    act: Reconcile.
    assert: The scaleset is not deleted — a transient API failure must never be read as
        "this scaleset is no longer wanted".
    """

    class _UpdateFailsClient(FakeGarmClient):
        def update_scaleset(self, scaleset_id, params):
            raise GarmApiError("boom")

    client = _UpdateFailsClient(
        providers=["openstack-demo"],
        scalesets=[_generation(_LABELS_OLD, id=1, image="ubuntu-20.04")],
    )

    with pytest.raises(GarmApiError):
        _reconcile(client, [_spec(labels=_LABELS_OLD)])

    assert client.deleted == []


def test_a_connection_error_aborts_the_pass_immediately():
    """
    arrange: Two specs and a GARM that is unreachable.
    act: Reconcile.
    assert: The error propagates without attempting the second spec — GARM is down, so
        retrying every remaining spec would only stall the hook.
    """

    class _UnreachableClient(FakeGarmClient):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.attempts = 0

        def create_org_scaleset(self, org_id, params):
            self.attempts += 1
            raise GarmConnectionError("connection refused")

    client = _UnreachableClient(providers=["openstack-demo"], scalesets=[])

    with pytest.raises(GarmConnectionError):
        _reconcile(client, [_spec(name="one"), _spec(name="two")])

    assert client.attempts == 1


class _UnreachableWhenRetiring(FakeGarmClient):
    def update_scaleset(self, scaleset_id, params):
        raise GarmConnectionError("connection refused")


class _UnreachableWhenCounting(FakeGarmClient):
    def list_scale_set_instances(self, scaleset_id):
        raise GarmConnectionError("connection refused")


class _UnreachableWhenDisabling(FakeGarmClient):
    def update_scaleset(self, scaleset_id, params):
        if params.enabled is False:
            raise GarmConnectionError("connection refused")


class _UnreachableWhenDeleting(FakeGarmClient):
    def delete_scaleset(self, scaleset_id):
        raise GarmConnectionError("connection refused")


@pytest.mark.parametrize(
    "client_class, old_overrides",
    [
        (_UnreachableWhenRetiring, {"enabled": True}),
        (_UnreachableWhenCounting, {"enabled": False}),
        (
            _UnreachableWhenDisabling,
            {"enabled": True, "max_runners": None, "min_idle_runners": None},
        ),
        (_UnreachableWhenDeleting, {"enabled": False}),
    ],
    ids=["retiring", "counting-runners", "disabling", "deleting"],
)
def test_a_connection_error_during_a_drain_is_not_reported_as_progress(
    client_class, old_overrides
):
    """
    arrange: A generation being retired or already draining, and a GARM that is unreachable
        at each of the calls the drain makes.
    act: Reconcile.
    assert: The error propagates rather than being contained as a per-scaleset failure, so
        the charm reports the outage instead of a drain that is not actually advancing.
        GarmConnectionError subclasses GarmApiError, so the containing handlers would
        otherwise swallow it and report progress.
    """
    client = client_class(
        providers=["openstack-demo"],
        scalesets=[
            _generation(_LABELS_OLD, id=1, **old_overrides),
            _generation(_LABELS_NEW, id=2),
        ],
    )

    with pytest.raises(GarmConnectionError):
        _reconcile(client, [_spec(labels=_LABELS_NEW)])


def test_duplicate_desired_names_are_ignored(caplog):
    """
    arrange: Two specs sharing a logical name but carrying different labels.
    act: Reconcile.
    assert: Only the first is applied, and the conflict is warned about — both would own
        the other's scaleset and retire it on every reconcile, replacing each other forever.
    """
    client = FakeGarmClient(providers=["openstack-demo"], scalesets=[])

    with caplog.at_level(logging.WARNING):
        progress = _reconcile(
            client,
            [_spec(labels=_LABELS_OLD), _spec(labels=_LABELS_NEW)],
        )

    assert [params.name for _, _, params in client.created] == [_OLD_NAME]
    assert progress == []
    assert "duplicate desired scaleset my-scaleset" in caplog.text


def test_identical_duplicate_specs_are_not_warned_about(caplog):
    """
    arrange: Two identical specs, as a multi-unit garm-configurator produces — the scaleset
        config is app-level, so every unit's databag yields the same spec.
    act: Reconcile.
    assert: One scaleset is created and nothing is warned about: the duplicate is the
        expected shape of a scaled configurator, not an operator misconfiguration, and
        warning on it would fire on every hook.
    """
    client = FakeGarmClient(providers=["openstack-demo"], scalesets=[])

    with caplog.at_level(logging.WARNING):
        _reconcile(client, [_spec(labels=_LABELS_OLD), _spec(labels=_LABELS_OLD)])

    assert [params.name for _, _, params in client.created] == [_OLD_NAME]
    assert "duplicate" not in caplog.text


def test_remote_shell_is_passed_in_create():
    """
    arrange: FakeGarmClient with the provider registered and no existing scalesets.
    act: Reconcile a spec asking for the GARM remote shell.
    assert: The created scaleset has the shell enabled.
    """
    client = FakeGarmClient(providers=["openstack-demo"], scalesets=[])
    _reconcile(client, [_spec(enable_shell=True)])

    _, _, params = client.created[0]
    assert params.enable_shell is True


@pytest.mark.parametrize(
    "observed, desired",
    [(None, True), (True, False)],
    ids=["turning-on", "turning-off"],
)
def test_remote_shell_drift_is_updated_in_place(observed, desired):
    """
    arrange: A live scaleset whose remote-shell setting differs from the spec. GARM omits the
        field when it is off, so an unset scaleset reads back as None rather than False.
    act: Reconcile.
    assert: The scaleset is updated rather than replaced — the shell is not part of the
        label hash, so toggling it must not drain and recreate a live scaleset.
    """
    client = FakeGarmClient(
        providers=["openstack-demo"], scalesets=[_existing_scaleset(enable_shell=observed)]
    )
    _reconcile(client, [_spec(enable_shell=desired)])

    assert client.created == []
    assert client.updated[0][1].enable_shell is desired
