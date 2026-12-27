# -*- coding: utf-8 -*-
#
# This file is part of REANA.
# Copyright (C) 2020, 2021, 2022, 2023, 2026 CERN.
#
# REANA is free software; you can redistribute it and/or modify it
# under the terms of the MIT License; see LICENSE file for more details.

"""REANA-DB models tests."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
import hashlib
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

import mock
import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from reana_db import database
import reana_db.models as models_module
from reana_db.models import (
    ALLOWED_WORKFLOW_STATUS_TRANSITIONS,
    AuditLogAction,
    InteractiveSession,
    Job,
    Resource,
    ResourceUnit,
    ResourceType,
    JobStatus,
    Service,
    ServiceStatus,
    ServiceType,
    User,
    UserWorkflow,
    Workflow,
    WorkflowResource,
    RunStatus,
    WorkspaceRetentionRule,
    WorkspaceRetentionRuleStatus,
)
from reana_db.utils import (
    get_default_quota_resource,
    update_users_cpu_quota,
    update_workflows_cpu_quota,
    update_workflows_disk_quota,
    update_users_disk_quota,
    update_workspace_retention_rules,
)


def test_user_idp_identity_is_unique(db, session):
    """Test that one issuer-subject pair identifies at most one user."""
    issuer = f"https://issuer-{uuid4()}.example.org"
    subject = str(uuid4())
    session.add(
        User(
            email=f"{uuid4()}@reana.io",
            idp_issuer=issuer,
            idp_subject=subject,
        )
    )
    session.commit()

    session.add(
        User(
            email=f"{uuid4()}@reana.io",
            idp_issuer=issuer,
            idp_subject=subject,
        )
    )
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()


def test_user_last_active_on_is_unset_until_recorded(session, new_user):
    """Test that users have no last active date until one is recorded."""
    assert new_user.last_active_on is None

    active_on = date(2026, 12, 3)
    session.query(User).filter_by(id_=new_user.id_).update(
        {User.last_active_on: active_on}
    )
    session.commit()
    session.refresh(new_user)

    assert new_user.last_active_on == active_on


@pytest.mark.parametrize(
    "idp_issuer,idp_subject",
    [
        ("https://issuer.example.org", None),
        (None, "subject"),
    ],
)
def test_user_idp_identity_must_be_complete(db, session, idp_issuer, idp_subject):
    """Test that an IdP identity cannot be only partially populated."""
    session.add(
        User(
            email=f"{uuid4()}@reana.io",
            idp_issuer=idp_issuer,
            idp_subject=idp_subject,
        )
    )
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()


def test_encrypted_secrets_round_trip_after_reload(db, session):
    """Test encrypted user and session secrets after an ORM reload."""
    webhook_secret = f"webhook-{uuid4()}"
    session_secret = f"session-{uuid4()}"
    user = User(
        email=f"{uuid4()}@reana.io",
        gitlab_webhook_secret=webhook_secret,
        gitlab_webhook_secret_expires_at=datetime.utcnow() + timedelta(days=1),
    )
    session.add(user)
    session.commit()
    user_id = user.id_

    session.expunge(user)
    reloaded_user = session.query(User).filter_by(id_=user_id).one()
    assert reloaded_user.gitlab_webhook_secret == webhook_secret
    assert (
        reloaded_user.gitlab_webhook_secret_digest
        == hashlib.sha256(webhook_secret.encode("utf-8")).hexdigest()
    )
    assert reloaded_user.gitlab_webhook_secret_expires_at > datetime.utcnow()

    interactive_session = InteractiveSession(
        name=f"session-{uuid4()}",
        path=f"/sessions/{uuid4()}",
        owner_id=user_id,
        session_secret=session_secret,
    )
    session.add(interactive_session)
    session.commit()
    interactive_session_id = interactive_session.id_

    session.expunge(interactive_session)
    reloaded_session = (
        session.query(InteractiveSession).filter_by(id_=interactive_session_id).one()
    )
    assert reloaded_session.session_secret == session_secret


def test_webhook_secret_reencryption_is_randomized(db, session):
    """AES-GCM uses a fresh nonce even when storing the same plaintext again."""
    secret = f"webhook-{uuid4()}"
    user = User(email=f"{uuid4()}@reana.io", gitlab_webhook_secret=secret)
    session.add(user)
    session.commit()
    first_ciphertext = session.execute(
        text("SELECT gitlab_webhook_secret FROM __reana.user_ WHERE id_ = :user_id"),
        {"user_id": user.id_},
    ).scalar_one()

    # Force two writes of the original value; assigning the identical Python
    # value twice without an intermediate change is intentionally elided by
    # SQLAlchemy's dirty tracking before the type's encryption hook runs.
    user.gitlab_webhook_secret = f"{secret}-temporary"
    session.commit()
    user.gitlab_webhook_secret = secret
    session.commit()
    second_ciphertext = session.execute(
        text("SELECT gitlab_webhook_secret FROM __reana.user_ WHERE id_ = :user_id"),
        {"user_id": user.id_},
    ).scalar_one()

    assert bytes(first_ciphertext) != bytes(second_ciphertext)
    assert (
        user.gitlab_webhook_secret_digest
        == hashlib.sha256(secret.encode("utf-8")).hexdigest()
    )


def test_webhook_secret_and_digest_must_be_set_together(db, session):
    """The database rejects drift between recoverable and lookup values."""
    user = User(
        email=f"{uuid4()}@reana.io",
        gitlab_webhook_secret=f"webhook-{uuid4()}",
    )
    session.add(user)
    session.commit()

    with pytest.raises(IntegrityError):
        session.execute(
            text(
                "UPDATE __reana.user_ SET gitlab_webhook_secret_digest = NULL "
                "WHERE id_ = :user_id"
            ),
            {"user_id": user.id_},
        )
        session.commit()
    session.rollback()


def test_webhook_secret_digest_is_unique(db, session):
    """Two users cannot be assigned the same webhook bearer secret."""
    secret = f"webhook-{uuid4()}"
    session.add(User(email=f"{uuid4()}@reana.io", gitlab_webhook_secret=secret))
    session.commit()

    session.add(User(email=f"{uuid4()}@reana.io", gitlab_webhook_secret=secret))
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()


def test_initialise_default_resources_converges_across_sessions(
    db, session, monkeypatch
):
    """Test simultaneous default-resource initialisation converges."""
    resource_names = {
        "cpu": f"processing-time-{uuid4()}",
        "disk": f"shared-storage-{uuid4()}",
    }
    monkeypatch.setattr(models_module, "DEFAULT_QUOTA_RESOURCES", resource_names)
    flush_barrier = Barrier(2)
    independent_session = sessionmaker(bind=database.engine)

    def initialise_resources():
        worker_session = independent_session()

        def wait_for_other_session(*args):
            flush_barrier.wait(timeout=10)

        event.listen(worker_session, "before_flush", wait_for_other_session, once=True)
        try:
            return len(Resource.initialise_default_resources(session=worker_session))
        finally:
            worker_session.close()

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _: initialise_resources(), range(2)))

        assert sorted(results) == [0, len(resource_names)]
        assert {
            resource.name
            for resource in session.query(Resource)
            .filter(Resource.name.in_(resource_names.values()))
            .all()
        } == set(resource_names.values())
    finally:
        session.query(Resource).filter(
            Resource.name.in_(resource_names.values())
        ).delete(synchronize_session=False)
        session.commit()


def test_initialise_default_resources_preserves_unrelated_integrity_error(
    monkeypatch,
):
    """Test resource initialisation does not hide other integrity failures."""
    monkeypatch.setattr(
        models_module,
        "DEFAULT_QUOTA_RESOURCES",
        {"cpu": "processing time", "disk": "shared storage"},
    )
    original_error = RuntimeError("unrelated constraint")
    original_error.diag = SimpleNamespace(constraint_name="some_other_constraint")
    integrity_error = IntegrityError("INSERT", {}, original_error)
    fake_session = mock.MagicMock()
    fake_session.query.return_value.all.return_value = []
    fake_session.commit.side_effect = integrity_error

    with pytest.raises(IntegrityError) as raised_error:
        Resource.initialise_default_resources(session=fake_session)

    assert raised_error.value is integrity_error
    fake_session.rollback.assert_called_once_with()


def test_initialize_user_quota_limits_uses_user_created_for_period_start(monkeypatch):
    """Test new users derive periodic CPU windows from their creation time."""
    created_at = datetime(2026, 4, 1, 13, 6, 32, 992595)
    cpu_resource = Resource(
        id_=uuid4(),
        name="processing time",
        type_=ResourceType.cpu,
        unit=ResourceUnit.milliseconds,
    )
    disk_resource = Resource(
        id_=uuid4(),
        name="shared storage",
        type_=ResourceType.disk,
        unit=ResourceUnit.bytes_,
    )
    resource_query = mock.MagicMock()
    resource_query.all.return_value = [cpu_resource, disk_resource]
    session = mock.MagicMock()
    session.query.return_value = resource_query

    monkeypatch.setattr(database, "Session", session)
    monkeypatch.setattr(models_module, "DEFAULT_QUOTA_CPU_PERIOD_RESET_MONTHS", 3)
    monkeypatch.setattr(models_module, "DEFAULT_QUOTA_LIMITS", {"cpu": 0, "disk": 0})
    get_current_period_start = mock.Mock(return_value=created_at)
    monkeypatch.setattr(
        models_module,
        "get_current_quota_period_start_at",
        get_current_period_start,
    )

    user = models_module.User(email=f"{uuid4()}@reana.io", created=created_at)

    cpu_user_resource = next(
        resource
        for resource in user.resources
        if resource.resource_id == cpu_resource.id_
    )
    disk_user_resource = next(
        resource
        for resource in user.resources
        if resource.resource_id == disk_resource.id_
    )

    assert cpu_user_resource.quota_period_months == 3
    assert cpu_user_resource.quota_period_start_at == created_at
    assert disk_user_resource.quota_period_months is None
    assert disk_user_resource.quota_period_start_at is None
    get_current_period_start.assert_called_once_with(
        reference_start_at=created_at, quota_period_months=3
    )


def test_initialize_user_quota_limits_falls_back_to_current_time(monkeypatch):
    """Test new users without a stored creation time use the current time."""
    current_time = datetime(2026, 4, 15, 8, 0, 0)
    cpu_resource = Resource(
        id_=uuid4(),
        name="processing time",
        type_=ResourceType.cpu,
        unit=ResourceUnit.milliseconds,
    )
    resource_query = mock.MagicMock()
    resource_query.all.return_value = [cpu_resource]
    session = mock.MagicMock()
    session.query.return_value = resource_query

    class MockDatetime(datetime):
        """Datetime helper returning a stable current timestamp."""

        @classmethod
        def utcnow(cls):
            return current_time

    monkeypatch.setattr(database, "Session", session)
    monkeypatch.setattr(models_module, "DEFAULT_QUOTA_CPU_PERIOD_RESET_MONTHS", 3)
    monkeypatch.setattr(models_module, "DEFAULT_QUOTA_LIMITS", {"cpu": 0, "disk": 0})
    monkeypatch.setattr(models_module, "datetime", MockDatetime)
    get_current_period_start = mock.Mock(return_value=current_time)
    monkeypatch.setattr(
        models_module,
        "get_current_quota_period_start_at",
        get_current_period_start,
    )

    user = models_module.User(email=f"{uuid4()}@reana.io")

    assert user.resources[0].quota_period_start_at == current_time
    get_current_period_start.assert_called_once_with(
        reference_start_at=current_time, quota_period_months=3
    )


def test_workflow_run_number_assignment(db, session, new_user):
    """Test workflow run number assignment."""
    workflow_name = "workflow"

    first_workflow = Workflow(
        id_=str(uuid4()),
        name=workflow_name,
        owner_id=new_user.id_,
        reana_specification=[],
        type_="serial",
        logs="",
    )
    session.add(first_workflow)
    session.commit()
    assert first_workflow.run_number == "1"
    assert first_workflow.run_number_major == 1
    assert first_workflow.run_number_minor == 0
    second_workflow = Workflow(
        id_=str(uuid4()),
        name=workflow_name,
        owner_id=new_user.id_,
        reana_specification=[],
        type_="serial",
        logs="",
    )
    session.add(second_workflow)
    session.commit()
    assert second_workflow.run_number == "2"
    assert second_workflow.run_number_major == 2
    assert second_workflow.run_number_minor == 0
    first_workflow_restart = Workflow(
        id_=str(uuid4()),
        name=workflow_name,
        owner_id=new_user.id_,
        reana_specification=[],
        type_="serial",
        logs="",
        restart=True,
        run_number=first_workflow.run_number,
    )
    session.add(first_workflow_restart)
    session.commit()
    assert first_workflow_restart.run_number == "1.1"
    assert first_workflow_restart.run_number_major == 1
    assert first_workflow_restart.run_number_minor == 1
    first_workflow_second_restart = Workflow(
        id_=str(uuid4()),
        name=workflow_name,
        owner_id=new_user.id_,
        reana_specification=[],
        type_="serial",
        logs="",
        restart=True,
        run_number=first_workflow_restart.run_number,
    )
    session.add(first_workflow_second_restart)
    session.commit()
    assert first_workflow_second_restart.run_number == "1.2"
    assert first_workflow_second_restart.run_number_major == 1
    assert first_workflow_second_restart.run_number_minor == 2


def test_workflow_retention_rules(db, session, new_user):
    """Test workflow retention rules."""

    def add_workflow(name, restart=False):
        workflow = Workflow(
            id_=str(uuid4()),
            name=name,
            owner_id=new_user.id_,
            reana_specification=[],
            type_="serial",
            logs="",
            restart=restart,
        )
        session.add(workflow)
        session.commit()
        return workflow

    def rule_status(workflow):
        return workflow.retention_rules[0].status

    retention_rules = [{"workspace_files": "**/*.root", "retention_days": 1}]
    workflow = add_workflow("workflow")
    workflow_restart = add_workflow("workflow", restart=True)
    workflow_another_name = add_workflow("another_name")

    workflow.set_workspace_retention_rules(retention_rules)
    workflow_restart.set_workspace_retention_rules(retention_rules)
    workflow_another_name.set_workspace_retention_rules(retention_rules)
    assert rule_status(workflow) == WorkspaceRetentionRuleStatus.created

    workflow.activate_workspace_retention_rules()
    assert rule_status(workflow) == WorkspaceRetentionRuleStatus.active

    workflow_restart.inactivate_workspace_retention_rules()
    assert rule_status(workflow) == WorkspaceRetentionRuleStatus.inactive
    assert rule_status(workflow_restart) == WorkspaceRetentionRuleStatus.inactive
    assert rule_status(workflow_another_name) == WorkspaceRetentionRuleStatus.created

    r = workflow_restart.retention_rules[0]
    r.status = WorkspaceRetentionRuleStatus.pending
    session.add(r)
    session.commit()
    assert workflow.workspace_has_pending_retention_rules()
    assert workflow_restart.workspace_has_pending_retention_rules()
    assert not workflow_another_name.workspace_has_pending_retention_rules()

    rules = workflow.retention_rules
    with pytest.raises(Exception) as e:
        update_workspace_retention_rules(rules, WorkspaceRetentionRuleStatus.created)
    assert "Cannot transition workspace retention rule" in e.value.args[0]

    with pytest.raises(Exception) as e:
        workflow.set_workspace_retention_rules(retention_rules)
    assert "duplicate key value violates unique constraint" in e.value.args[0]


def test_workspace_retention_rule_updates_can_defer_commit(monkeypatch):
    """Test retention rule updates can participate in a caller transaction."""
    session = mock.MagicMock()
    monkeypatch.setattr(database, "Session", session)
    workflow = mock.Mock(id_=uuid4())
    retention_rules = [{"workspace_files": "**/*.root", "retention_days": 1}]

    Workflow.set_workspace_retention_rules(workflow, retention_rules, commit=False)

    session.add.assert_called_once()
    session.commit.assert_not_called()

    session.reset_mock()
    Workflow.set_workspace_retention_rules(workflow, retention_rules)
    session.commit.assert_called_once_with()


def test_deferred_retention_status_updates_see_staged_rules(db, session, new_user):
    """Deferred helper calls compose into one visible caller transaction."""
    rules = [{"workspace_files": "**/*.root", "retention_days": 1}]
    workflow = Workflow(
        id_=str(uuid4()),
        name="deferred-rules",
        owner_id=new_user.id_,
        reana_specification=[],
        type_="serial",
        logs="",
    )
    session.add(workflow)
    session.commit()

    workflow.set_workspace_retention_rules(rules, commit=False)
    workflow.activate_workspace_retention_rules(commit=False)
    session.commit()
    session.expire_all()
    assert workflow.retention_rules[0].status == WorkspaceRetentionRuleStatus.active

    restart = Workflow(
        id_=str(uuid4()),
        name=workflow.name,
        owner_id=new_user.id_,
        reana_specification=[],
        type_="serial",
        logs="",
        restart=True,
    )
    session.add(restart)
    restart.set_workspace_retention_rules(rules, commit=False)
    restart.inactivate_workspace_retention_rules(commit=False)
    session.commit()
    session.expire_all()
    assert workflow.retention_rules[0].status == WorkspaceRetentionRuleStatus.inactive
    assert restart.retention_rules[0].status == WorkspaceRetentionRuleStatus.inactive


@pytest.mark.parametrize(
    "method_name,query_method",
    [
        ("activate_workspace_retention_rules", "filter_by"),
        ("inactivate_workspace_retention_rules", "join_filter"),
    ],
)
def test_workspace_retention_status_methods_forward_commit(
    monkeypatch, method_name, query_method
):
    """Test workflow retention status helpers forward transaction control."""
    session = mock.MagicMock()
    monkeypatch.setattr(database, "Session", session)
    update_rules = mock.Mock()
    monkeypatch.setattr(models_module, "update_workspace_retention_rules", update_rules)
    workflow = mock.Mock(id_=uuid4())
    workflow.get_all_restarts.return_value.subquery.return_value = mock.Mock()

    getattr(Workflow, method_name)(workflow, commit=False)

    if query_method == "filter_by":
        rules = session.query.return_value.filter_by.return_value
    else:
        rules = session.query.return_value.join.return_value.filter.return_value
    update_rules.assert_called_once_with(rules, mock.ANY, commit=False)

    update_rules.reset_mock()
    getattr(Workflow, method_name)(workflow)
    update_rules.assert_called_once_with(mock.ANY, mock.ANY, commit=True)


def test_update_workspace_retention_rules_commit_defaults_to_true(monkeypatch):
    """Test standalone retention updates keep their historical commit behavior."""
    session = mock.MagicMock()
    monkeypatch.setattr(database, "Session", session)
    rule = mock.Mock(
        status=WorkspaceRetentionRuleStatus.created,
        retention_days=1,
    )
    rule.can_transition_to.return_value = True

    update_workspace_retention_rules(
        [rule], WorkspaceRetentionRuleStatus.active, commit=False
    )
    session.flush.assert_called_once_with()
    session.commit.assert_not_called()

    update_workspace_retention_rules([rule], WorkspaceRetentionRuleStatus.inactive)
    session.commit.assert_called_once_with()


@mock.patch(
    "reana_commons.utils.get_disk_usage", return_value=[{"size": {"raw": "128"}}]
)
@pytest.mark.parametrize(
    "from_status, to_status, can_transition",
    [
        (RunStatus.created, RunStatus.failed, False),
        (RunStatus.created, RunStatus.finished, False),
        (RunStatus.created, RunStatus.stopped, False),
        (RunStatus.created, RunStatus.running, False),
        (RunStatus.created, RunStatus.pending, False),
        (RunStatus.queued, RunStatus.failed, True),
        (RunStatus.queued, RunStatus.finished, False),
        (RunStatus.queued, RunStatus.stopped, False),
        (RunStatus.queued, RunStatus.running, False),
        (RunStatus.pending, RunStatus.failed, False),
        (RunStatus.pending, RunStatus.finished, False),
        (RunStatus.pending, RunStatus.stopped, False),
        (RunStatus.pending, RunStatus.created, False),
        (RunStatus.deleted, RunStatus.created, False),
        (RunStatus.deleted, RunStatus.failed, False),
        (RunStatus.deleted, RunStatus.finished, False),
        (RunStatus.deleted, RunStatus.stopped, False),
        (RunStatus.failed, RunStatus.created, False),
        (RunStatus.failed, RunStatus.finished, False),
        (RunStatus.failed, RunStatus.stopped, False),
        (RunStatus.finished, RunStatus.created, False),
        (RunStatus.finished, RunStatus.failed, False),
        (RunStatus.finished, RunStatus.stopped, False),
        (RunStatus.running, RunStatus.created, False),
        (RunStatus.running, RunStatus.deleted, False),
        (RunStatus.stopped, RunStatus.created, False),
        (RunStatus.stopped, RunStatus.failed, False),
        (RunStatus.stopped, RunStatus.finished, False),
        (RunStatus.stopped, RunStatus.running, False),
    ]
    + [tuple + (True,) for tuple in ALLOWED_WORKFLOW_STATUS_TRANSITIONS],
)
def test_workflow_can_transition_to(
    db, session, from_status, to_status, can_transition, new_user
):
    """Test workflow run number assignment."""
    workflow_name = "test-workflow"
    workflow = Workflow(
        id_=str(uuid4()),
        name=workflow_name,
        owner_id=new_user.id_,
        reana_specification=[],
        type_="serial",
        logs="",
        status=from_status,
    )
    session.add(workflow)
    session.commit()
    assert workflow.can_transition_to(to_status) is can_transition


@pytest.mark.parametrize(
    "action, can_do",
    [
        (AuditLogAction.request_token, True),
        ("request_token", True),
        ("delete_database", False),
    ],
)
def test_audit_action(session, new_user, action, can_do):
    """Test audit log actions creation."""
    details = {"reason": "Use REANA."}

    def _audit_action():
        audited_action = new_user.log_action(action, details)
        return audited_action

    if can_do:
        audited_action = _audit_action()
        assert audited_action.action == getattr(
            AuditLogAction, getattr(action, "name", action)
        )
        assert audited_action.details == details
    else:
        with pytest.raises(Exception):
            _audit_action()


@mock.patch(
    "reana_commons.utils.get_disk_usage", return_value=[{"size": {"raw": "128"}}]
)
@mock.patch(
    "reana_db.models.WORKFLOW_TERMINATION_QUOTA_UPDATE_POLICY",
    [ResourceType.cpu.name, ResourceType.disk.name],
)
@mock.patch(
    "reana_db.utils.WORKFLOW_TERMINATION_QUOTA_UPDATE_POLICY",
    [ResourceType.cpu.name, ResourceType.disk.name],
)
def test_workflow_cpu_quota_usage_update(db, session, run_workflow):
    """Test quota usage update once workflow is finished/stopped/failed."""
    time_elapsed_seconds = 0.5
    workflow = run_workflow(time_elapsed_seconds=time_elapsed_seconds)
    cpu_resource = get_default_quota_resource(ResourceType.cpu.name)
    cpu_milliseconds = (
        session.query(WorkflowResource)
        .filter_by(workflow_id=workflow.id_, resource_id=cpu_resource.id_)
        .first()
        .quota_used
    )
    assert cpu_milliseconds >= time_elapsed_seconds * 1000


@pytest.mark.parametrize(
    "workflow_termination_quota_update_policy",
    [
        ([ResourceType.cpu.name, ResourceType.disk.name],),
        ([ResourceType.cpu.name]),
        ([ResourceType.disk.name]),
        ([]),
    ],
)
@mock.patch("reana_db.utils.get_disk_usage", return_value=[{"size": {"raw": "128"}}])
def test_workflow_termination_user_quota_usage(
    db, session, new_user, run_workflow, workflow_termination_quota_update_policy
):
    """Test aggregated CPU usage per user."""
    with mock.patch(
        "reana_db.models.WORKFLOW_TERMINATION_QUOTA_UPDATE_POLICY",
        workflow_termination_quota_update_policy,
    ), mock.patch(
        "reana_db.utils.WORKFLOW_TERMINATION_QUOTA_UPDATE_POLICY",
        workflow_termination_quota_update_policy,
    ):
        time_elapsed_seconds = 0.5
        num_workflows = 2
        for n in range(num_workflows):
            run_workflow(time_elapsed_seconds=time_elapsed_seconds)

        quota_usage = new_user.get_quota_usage()

        if ResourceType.cpu.name in workflow_termination_quota_update_policy:
            assert (
                quota_usage["cpu"]["usage"]["raw"]
                >= num_workflows * time_elapsed_seconds * 1000
            )
        else:
            quota_usage["cpu"]["usage"]["raw"] == 0

        if ResourceType.disk.name in workflow_termination_quota_update_policy:
            assert quota_usage["disk"]["usage"]["raw"] == 128 * num_workflows
        else:
            quota_usage["disk"]["usage"]["raw"] == 0


@pytest.mark.parametrize(
    "workflow_termination_quota_update_policy, periodic_update",
    [
        ([], True),
        ([], False),
        ([ResourceType.cpu.name], False),
        ([ResourceType.cpu.name], True),
    ],
)
def test_all_users_cpu_quota_usage_update(
    db,
    session,
    new_user,
    run_workflow,
    workflow_termination_quota_update_policy,
    periodic_update,
):
    """Test CPU periodic update cronjob functionality."""
    with mock.patch(
        "reana_db.models.WORKFLOW_TERMINATION_QUOTA_UPDATE_POLICY",
        workflow_termination_quota_update_policy,
    ), mock.patch(
        "reana_db.utils.WORKFLOW_TERMINATION_QUOTA_UPDATE_POLICY",
        workflow_termination_quota_update_policy,
    ), mock.patch(
        "reana_db.utils.PERIODIC_RESOURCE_QUOTA_UPDATE_POLICY",
        periodic_update,
    ):
        time_elapsed_seconds = 0.5
        num_workflows = 2
        for n in range(num_workflows):
            run_workflow(time_elapsed_seconds=time_elapsed_seconds)

        quota_cpu_usage = new_user.get_quota_usage()["cpu"]["usage"]["raw"]
        if workflow_termination_quota_update_policy:
            assert quota_cpu_usage >= num_workflows * time_elapsed_seconds * 1000
        else:
            assert quota_cpu_usage == 0

        update_workflows_cpu_quota()
        update_users_cpu_quota()

        quota_cpu_usage = new_user.get_quota_usage()["cpu"]["usage"]["raw"]
        if workflow_termination_quota_update_policy or periodic_update:
            assert quota_cpu_usage >= num_workflows * time_elapsed_seconds * 1000
        else:
            assert quota_cpu_usage == 0


@pytest.mark.parametrize(
    "workflow_termination_quota_update_policy, periodic_update",
    [
        ([], True),
        ([], False),
        ([ResourceType.disk.name], False),
        ([ResourceType.disk.name], True),
    ],
)
def test_all_users_disk_quota_usage_update(
    db,
    session,
    new_user,
    run_workflow,
    workflow_termination_quota_update_policy,
    periodic_update,
):
    """Test disk periodic update cronjob functionality."""
    num_workflows = 2
    dir_size = 128
    with mock.patch(
        "reana_db.models.WORKFLOW_TERMINATION_QUOTA_UPDATE_POLICY",
        workflow_termination_quota_update_policy,
    ), mock.patch(
        "reana_db.utils.WORKFLOW_TERMINATION_QUOTA_UPDATE_POLICY",
        workflow_termination_quota_update_policy,
    ), mock.patch(
        "reana_db.utils.PERIODIC_RESOURCE_QUOTA_UPDATE_POLICY",
        periodic_update,
    ), mock.patch(
        "reana_db.utils.get_disk_usage", return_value=[{"size": {"raw": str(dir_size)}}]
    ):
        workflows = [run_workflow() for n in range(num_workflows)]

        quota_disk_usage = new_user.get_quota_usage()["disk"]["usage"]["raw"]
        if workflow_termination_quota_update_policy:
            for wf in workflows:
                assert wf.resources[0].quota_used == dir_size
            assert quota_disk_usage == dir_size * num_workflows
        else:
            assert quota_disk_usage == 0

        update_workflows_disk_quota()
        update_users_disk_quota()

        quota_disk_usage = new_user.get_quota_usage()["disk"]["usage"]["raw"]
        if workflow_termination_quota_update_policy or periodic_update:
            for wf in workflows:
                assert wf.resources[0].quota_used == dir_size
            assert quota_disk_usage == dir_size * num_workflows
        else:
            assert quota_disk_usage == 0


@pytest.mark.parametrize(
    "unit, value, human_readable_string",
    [
        # Milliseconds VS human readable
        (ResourceUnit.milliseconds, 0, "0s"),
        (ResourceUnit.milliseconds, 1000 * 35, "35s"),
        (ResourceUnit.milliseconds, 1000 * 60 * 7 + 1000 * 40, "7m 40s"),
        (ResourceUnit.milliseconds, 1000 * 60 * 60 * 2, "2h"),
        (ResourceUnit.milliseconds, 1000 * 60 * 60 * 2 + 1000 * 60 * 20, "2h 20m"),
        (
            ResourceUnit.milliseconds,
            1000 * 60 * 60 * 2 + 1000 * 60 * 35 + 1000 * 10,
            "2h 35m 10s",
        ),
        (ResourceUnit.milliseconds, -1000 * 35, "-35s"),
        (ResourceUnit.milliseconds, -1000 * 60 * 60 * 3 - 1000 * 35, "-3h 35s"),
        # Bytes VS human readable
        (ResourceUnit.bytes_, 0, "0 Bytes"),
        (ResourceUnit.bytes_, 1024 * 35, "35 KiB"),
        (ResourceUnit.bytes_, 1024 * 200 + 512, "200.5 KiB"),
        (ResourceUnit.bytes_, 1024**2, "1 MiB"),
        (ResourceUnit.bytes_, 1024**2 + 1024 * 768, "1.75 MiB"),
        (ResourceUnit.bytes_, 1024**3 * 5 + 1024**2 * 100, "5.1 GiB"),
        (ResourceUnit.bytes_, 1024**4 + 1024**3 * 256, "1.25 TiB"),
        (ResourceUnit.bytes_, -1024 * 35, "-35 KiB"),
        (ResourceUnit.bytes_, -(1024**4) - 1024**3 * 256, "-1.25 TiB"),
    ],
)
def test_human_readable_unit_values(unit, value, human_readable_string):
    """Test converting units from canonical values to human-readable string."""
    assert ResourceUnit.human_readable_unit(unit, value) == human_readable_string


@pytest.mark.parametrize(
    "status", [JobStatus.finished, JobStatus.failed, JobStatus.stopped]
)
def test_job_end_time(session, run_workflow, status):
    """Persist the end time for every terminal state without changing the start."""
    workflow = run_workflow(finish=False)
    job = Job(workflow_uuid=workflow.id_, status=JobStatus.running)
    session.add(job)
    session.commit()
    started_at = job.started_at
    assert job.finished_at is None

    job.status = status
    session.flush()
    session.rollback()
    assert job.status == JobStatus.running
    assert job.finished_at is None

    job.status = status
    session.commit()
    session.refresh(job)
    assert job.status == status
    assert job.started_at == started_at
    assert job.finished_at is not None
    assert job.finished_at >= started_at

    finished_at = job.finished_at
    session.expire(job)
    job.status = status
    session.commit()
    assert job.finished_at == finished_at


def test_expired_job_status_does_not_flush_pending_jobs(run_workflow):
    """Changing an expired status must leave incomplete jobs pending."""
    workflow = run_workflow(finish=False)
    independent_session = sessionmaker(bind=database.engine, autoflush=True)
    with independent_session() as session:
        job = Job(workflow_uuid=workflow.id_, status=JobStatus.running)
        session.add(job)
        session.flush()
        session.expire(job)

        pending = Job()  # The caller has yet to assign its workflow.
        session.add(pending)
        job.status = JobStatus.stopped

        assert pending in session.new
        assert session.autoflush
        assert job.finished_at is not None


@pytest.mark.parametrize(
    "REANA_RUNTIME_KUBERNETES_KEEP_ALIVE_JOBS_WITH_STATUSES, job_status, should_cleanup, class_, emits_warning",
    [
        (["failed", "finished"], RunStatus.finished, False, RunStatus, False),
        (["failed"], RunStatus.finished, True, RunStatus, False),
        (["failed"], "finished", True, RunStatus, False),
        (["failed", "finished"], JobStatus.finished, False, JobStatus, False),
        (["failed"], JobStatus.failed, False, JobStatus, False),
        (["failed"], "failed", False, JobStatus, False),
        (["faild"], "failed", True, JobStatus, True),
        ([], "failed", True, JobStatus, False),
    ],
)
def test_should_cleanup_job(
    REANA_RUNTIME_KUBERNETES_KEEP_ALIVE_JOBS_WITH_STATUSES,
    job_status,
    should_cleanup,
    class_,
    emits_warning,
    caplog,
):
    """Test logic to determine whether jobs should be cleaned up depending on their status."""
    with mock.patch(
        "reana_db.models.REANA_RUNTIME_KUBERNETES_KEEP_ALIVE_JOBS_WITH_STATUSES",
        REANA_RUNTIME_KUBERNETES_KEEP_ALIVE_JOBS_WITH_STATUSES,
    ):
        assert class_.should_cleanup_job(job_status) == should_cleanup
        if emits_warning:
            assert any(
                s in caplog.text
                for s in REANA_RUNTIME_KUBERNETES_KEEP_ALIVE_JOBS_WITH_STATUSES
            )


def _make_workflow(session, owner_id, compute_backends, status, uses_dask=False):
    """Persist a workflow with the given backends, status and optional Dask service."""
    workflow = Workflow(
        id_=uuid4(),
        name="wf_{}".format(uuid4()),
        owner_id=owner_id,
        reana_specification=[],
        type_="serial",
        status=status,
        compute_backends=compute_backends,
    )
    if uses_dask:
        workflow.services.append(
            Service(
                name=f"dask-{workflow.id_}",
                uri=f"/{workflow.id_}/dashboard",
                type_=ServiceType.dask,
                status=ServiceStatus.created,
            )
        )
    session.add(workflow)
    session.commit()
    return workflow


def test_count_active_per_backend(db, session, new_user):
    """count_active_per_backend counts active workflows per backend and Dask.

    Counts are keyed by the backend identifier exactly as stored in
    ``compute_backends`` (e.g. ``htcondorcern``), derived from the workflows
    themselves rather than a fixed list of known backends.
    """
    # Hybrid (counts towards both kubernetes and htcondorcern), running.
    _make_workflow(
        session, new_user.id_, ["kubernetes", "htcondorcern"], RunStatus.running
    )
    # External-only HTCondor, pending (still active).
    _make_workflow(session, new_user.id_, ["htcondorcern"], RunStatus.pending)
    # Dask-on-Slurm, running.
    _make_workflow(
        session, new_user.id_, ["slurmcern"], RunStatus.running, uses_dask=True
    )
    # Finished workflow must be ignored.
    _make_workflow(session, new_user.id_, ["kubernetes"], RunStatus.finished)

    # Scope by owner for deterministic counts (the DB is shared across tests).
    counts = Workflow.count_active_per_backend(owner_id=new_user.id_)
    assert counts["kubernetes"] == 1
    assert counts["htcondorcern"] == 2
    assert counts["slurmcern"] == 1
    assert counts["dask"] == 1

    # An unrelated owner has none of these workflows.
    assert (
        Workflow.count_active_per_backend(owner_id=uuid4()).get("htcondorcern", 0) == 0
    )


def test_overload_priority_reflects_worst_backend(db, session, new_user):
    """The overload factor tracks the most-saturated capped resource."""
    # Saturate only the Dask cap (5) while the HTCondor cap stays roomy.
    with mock.patch(
        "reana_commons.config.REANA_MAX_CONCURRENT_BATCH_WORKFLOWS_PER_BACKEND",
        {"htcondorcern": 200},
    ), mock.patch("reana_commons.config.REANA_MAX_CONCURRENT_DASK_WORKFLOWS", 5):
        for _ in range(5):
            _make_workflow(
                session,
                new_user.id_,
                ["htcondorcern"],
                RunStatus.running,
                uses_dask=True,
            )
        # 5/5 Dask saturated → overload factor floors at 0.1 even though the
        # HTCondor cap (5/200) is nowhere near full.
        assert new_user.get_workflow_overload_priority() == 0.1


def test_overload_priority_with_closed_backend(db, session, new_user):
    """A backend capped at zero saturates any user holding a workflow on it.

    Skipping zero caps as falsy would leave such a user at full priority, which
    the scheduler would then immediately contradict by admitting nothing.
    """
    with mock.patch(
        "reana_commons.config.REANA_MAX_CONCURRENT_BATCH_WORKFLOWS_PER_BACKEND",
        {"htcondorcern": 0},
    ):
        # No workflow on the closed backend yet, so it does not weigh in.
        _make_workflow(session, new_user.id_, ["kubernetes"], RunStatus.running)
        assert new_user.get_workflow_overload_priority() > 0.1

        _make_workflow(session, new_user.id_, ["htcondorcern"], RunStatus.running)
        assert new_user.get_workflow_overload_priority() == 0.1


@pytest.mark.parametrize(
    "running_workflows, max_concurrent_k8s,  priority",
    [
        (2, 10, 0.82),
        (3, 10, 0.73),
        (4, 10, 0.64),
        (11, 10, 0.1),
        (15, 30, 0.55),
        (12, 30, 0.64),
        (30, 30, 0.1),
        (17, 50, 0.69),
        (7, 64, 0.9),
    ],
)
def test_get_workflow_overload_priority(
    run_workflow,
    running_workflows,
    max_concurrent_k8s,
    priority,
):
    """Test logic to determine workflow overload priority factor based on running workflows.

    ``run_workflow`` produces Kubernetes-only workflows, so the user's overload is
    driven entirely by the Kubernetes per-backend cap here.
    """
    with mock.patch(
        "reana_commons.config.REANA_MAX_CONCURRENT_K8S_BATCH_WORKFLOWS",
        max_concurrent_k8s,
    ):
        for _ in range(running_workflows):
            workflow = run_workflow(finish=False)

        assert workflow.owner.get_workflow_overload_priority() == priority


@pytest.mark.parametrize(
    "complexity,priority,cluster_memory",
    [
        ([(1, 8589934592.0), (2, 4294967296.0), (5, 4294967296.0)], 55, 85899345920.0),
        ([(2, 8)], 96, 400),
        ([(1, 6), (1, 6)], 97, 400),
        ([(5, 2), (5, 2)], 95, 400),
        ([(1, 396)], 1, 400),
        ([(1, 401)], 0, 400),
        ([], 0, 100),
        ([(3, 5), (1, 5)], 80, 100),
        ([(3, 20), (2, 10)], 20, 100),
        ([(2, 20), (5, 1)], 55, 100),
        ([(1, 1), (1, 1)], 98, 100),
        ([(1, 10), (1, 20), (1, 5), (1, 5), (1, 10), (1, 10)], 40, 100),
    ],
)
def test_get_workflow_complexity_priority(
    run_workflow, session, complexity, priority, cluster_memory
):
    """Test ``get_complexity_priority``."""
    workflow = run_workflow(finish=False)
    workflow.complexity = complexity
    session.commit()
    assert workflow.get_complexity_priority(cluster_memory) == priority


@pytest.mark.parametrize(
    "valid_until, is_active",
    [
        (None, True),
        (date.today(), True),
        (date.today() - timedelta(days=1), False),
        (datetime.combine(date.today(), datetime.min.time()), True),
        (
            datetime.combine(date.today(), datetime.min.time()) - timedelta(days=1),
            False,
        ),
    ],
)
def test_user_workflow_is_active(valid_until, is_active):
    """Test ``UserWorkflow.is_active`` with the date of a new share and a stored one."""
    assert UserWorkflow(valid_until=valid_until).is_active == is_active
