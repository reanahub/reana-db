# -*- coding: utf-8 -*-
#
# This file is part of REANA.
# Copyright (C) 2019, 2020, 2021, 2022, 2023, 2026 CERN.
#
# REANA is free software; you can redistribute it and/or modify it
# under the terms of the MIT License; see LICENSE file for more details.

"""REANA-DB utils tests."""

from __future__ import absolute_import, print_function
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from datetime import datetime, timedelta
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

import mock
import pytest
from sqlalchemy.orm import sessionmaker

from reana_commons.config import SHARED_VOLUME_PATH

import reana_db.utils as utils
from reana_db import database
from reana_db import config as db_config
from reana_db.models import (
    InteractiveSession,
    ResourceType,
    User,
    UserResource,
    UserWorkflow,
    Workflow,
    WorkflowResource,
)
from reana_db.secrets import compute_lookup_digest
from reana_db.utils import (
    _advance_user_cpu_quota_period_if_needed,
    _add_months,
    _get_accounted_workflow_cpu_milliseconds,
    _get_current_user_cpu_quota_period_start_at,
    _get_workflow_with_uuid_or_name,
    get_current_quota_period_start_at,
    get_default_quota_resource,
    split_run_number,
    store_workflow_disk_quota,
    update_users_cpu_quota,
    update_users_disk_quota,
    update_workflow_cpu_quota,
    update_workflows_cpu_quota,
    update_workflows_disk_quota,
    change_key_encrypted_columns,
)


@pytest.mark.parametrize(
    "run_number, run_number_major, run_number_minor",
    [
        ("1", 1, 0),
        ("156.12", 156, 12),
        ("2.4", 2, 4),
        (3.22, 3, 22),
        pytest.param(
            "1.2.3",
            None,
            None,
            marks=pytest.mark.xfail(raises=ValueError, strict=True),
        ),
    ],
)
def test_split_run_number(run_number, run_number_major, run_number_minor):
    """Tests for split_run_number()."""
    assert split_run_number(run_number) == (run_number_major, run_number_minor)


@pytest.mark.parametrize(
    "user_id,workflow_id,workspace_root_path,workspace_path",
    [
        (0, None, None, SHARED_VOLUME_PATH + "/users/0/workflows"),
        (0, 1, None, SHARED_VOLUME_PATH + "/users/0/workflows/1"),
        (0, 1, "/eos/myanalysis", "/eos/myanalysis/1"),
        (0, 1, SHARED_VOLUME_PATH, SHARED_VOLUME_PATH + "/users/0/workflows/1"),
        (0, 1, SHARED_VOLUME_PATH + "/db", SHARED_VOLUME_PATH + "/users/0/workflows/1"),
    ],
)
def test_build_workspace_path(
    user_id, workflow_id, workspace_root_path, workspace_path
):
    """Tests for build_workspace_path()."""
    from reana_db.utils import build_workspace_path

    assert (
        build_workspace_path(
            user_id=user_id,
            workflow_id=workflow_id,
            workspace_root_path=workspace_root_path,
        )
        == workspace_path
    )


def test_get_workflow_with_uuid_or_name(session, new_user):
    """Tests for _get_workflow_with_uuid_or_name."""
    workflow = Workflow(
        id_=uuid4(),
        name="workflow",
        owner_id=new_user.id_,
        reana_specification=[],
        type_="serial",
        logs="",
    )
    session.add(workflow)
    session.commit()

    user_uuid = str(new_user.id_)
    assert workflow == _get_workflow_with_uuid_or_name(str(workflow.id_), user_uuid)
    assert workflow == _get_workflow_with_uuid_or_name(workflow.name, user_uuid)
    assert workflow == _get_workflow_with_uuid_or_name(f"{workflow.name}.1", user_uuid)

    # Check that an exception is raised when passing the wrong owner
    another_user_uuid = str(uuid4())
    with pytest.raises(ValueError):
        _get_workflow_with_uuid_or_name(str(workflow.id_), another_user_uuid)
    with pytest.raises(ValueError):
        _get_workflow_with_uuid_or_name(workflow.name, another_user_uuid)
    with pytest.raises(ValueError):
        _get_workflow_with_uuid_or_name(f"{workflow.name}.1", another_user_uuid)


@pytest.mark.parametrize(
    "valid_until_days, is_active",
    [(None, True), (1, True), (0, True), (-1, False)],
)
def test_get_workflow_with_uuid_or_name_applies_share_expiry(
    session, new_user, valid_until_days, is_active
):
    """A recipient can look up a shared workflow until the share expires."""
    workflow = Workflow(
        id_=uuid4(),
        name="shared-workflow",
        owner_id=new_user.id_,
        reana_specification=[],
        type_="serial",
        logs="",
    )
    recipient = User(email=f"{uuid4()}@reana.io")
    session.add_all([workflow, recipient])
    session.flush()
    valid_until = None
    if valid_until_days is not None:
        # Shares store the date of their last valid day at midnight.
        today = datetime.combine(datetime.now().date(), datetime.min.time())
        valid_until = today + timedelta(days=valid_until_days)
    share = UserWorkflow(
        workflow_id=workflow.id_, user_id=recipient.id_, valid_until=valid_until
    )
    session.add(share)
    session.commit()

    assert share.is_active == is_active
    for workflow_id_or_name in (str(workflow.id_), workflow.name, f"{workflow.name}.1"):
        # The owner keeps access, whatever the state of the share.
        assert workflow == _get_workflow_with_uuid_or_name(
            workflow_id_or_name, str(new_user.id_), True
        )
        if is_active:
            assert workflow == _get_workflow_with_uuid_or_name(
                workflow_id_or_name, str(recipient.id_), True
            )
        else:
            with pytest.raises(ValueError):
                _get_workflow_with_uuid_or_name(
                    workflow_id_or_name, str(recipient.id_), True
                )


@pytest.mark.parametrize(
    "quota_period_start_at, expected_milliseconds",
    [
        (None, 30 * 60 * 1000),
        (datetime(2026, 4, 1, 10, 10, 0), 20 * 60 * 1000),
        (datetime(2026, 4, 1, 11, 0, 0), 0),
    ],
)
def test_get_accounted_workflow_cpu_milliseconds(
    quota_period_start_at, expected_milliseconds
):
    """Test workflow CPU accounting inside a periodic quota window."""
    workflow = SimpleNamespace(
        run_started_at=datetime(2026, 4, 1, 10, 0, 0),
        run_finished_at=datetime(2026, 4, 1, 10, 30, 0),
        run_stopped_at=None,
    )

    assert (
        _get_accounted_workflow_cpu_milliseconds(
            workflow, quota_period_start_at=quota_period_start_at
        )
        == expected_milliseconds
    )


@pytest.mark.parametrize(
    "dt, months, expected",
    [
        (datetime(2026, 1, 31, 12, 0, 0), 1, datetime(2026, 2, 28, 12, 0, 0)),
        (datetime(2024, 2, 29, 8, 15, 0), 12, datetime(2025, 2, 28, 8, 15, 0)),
        (datetime(2026, 12, 31, 23, 30, 0), 2, datetime(2027, 2, 28, 23, 30, 0)),
    ],
)
def test_add_months_clamps_to_last_valid_day(dt, months, expected):
    """Test month addition clamps to the last valid day of the target month."""
    assert _add_months(dt, months) == expected


@pytest.mark.parametrize(
    "reference_start_at, quota_period_months, now, expected",
    [
        (None, 3, datetime(2026, 4, 14, 0, 0, 0), None),
        (
            datetime(2026, 1, 15, 12, 0, 0),
            3,
            datetime(2026, 5, 20, 0, 0, 0),
            datetime(2026, 4, 15, 12, 0, 0),
        ),
        (
            datetime(2026, 1, 31, 12, 0, 0),
            1,
            datetime(2027, 3, 1, 0, 0, 0),
            datetime(2027, 2, 28, 12, 0, 0),
        ),
    ],
)
def test_get_current_quota_period_start_at(
    reference_start_at, quota_period_months, now, expected
):
    """Test deriving the active quota period from a reference timestamp."""
    assert (
        get_current_quota_period_start_at(
            reference_start_at, quota_period_months, now=now
        )
        == expected
    )


def test_get_current_user_cpu_quota_period_start_at_falls_back_to_user_created():
    """Test periodic CPU quota fallback to the account creation timestamp."""
    user_resource_quota = SimpleNamespace(
        quota_period_months=3,
        quota_period_start_at=None,
        user=SimpleNamespace(created=datetime(2026, 1, 15, 12, 0, 0)),
    )

    assert _get_current_user_cpu_quota_period_start_at(
        user_resource_quota, now=datetime(2026, 5, 20, 0, 0, 0)
    ) == datetime(2026, 4, 15, 12, 0, 0)


def test_advance_user_cpu_quota_period_if_needed_updates_stored_period_start():
    """Test advancing a stored periodic CPU quota window to the current one."""
    user_resource_quota = SimpleNamespace(
        quota_period_months=3,
        quota_period_start_at=datetime(2026, 1, 15, 12, 0, 0),
        user=SimpleNamespace(created=datetime(2026, 1, 15, 12, 0, 0)),
        user_id="user-1",
    )

    assert _advance_user_cpu_quota_period_if_needed(
        user_resource_quota, now=datetime(2026, 5, 20, 0, 0, 0)
    )
    assert user_resource_quota.quota_period_start_at == datetime(2026, 4, 15, 12, 0, 0)
    assert not _advance_user_cpu_quota_period_if_needed(
        user_resource_quota, now=datetime(2026, 5, 20, 0, 0, 0)
    )


def test_update_workflow_cpu_quota_respects_override_policy_checks(monkeypatch):
    """Test manual CPU quota refresh overrides policy checks."""
    session = mock.MagicMock()
    workflow_resource_query = mock.MagicMock()
    workflow_resource_query.filter_by.return_value.one_or_none.return_value = None
    session.query.return_value = workflow_resource_query

    monkeypatch.setattr(database, "Session", session)
    monkeypatch.setattr(utils, "should_skip_quota_update", mock.Mock(return_value=True))
    monkeypatch.setattr(
        utils,
        "get_default_quota_resource",
        mock.Mock(return_value=SimpleNamespace(id_="cpu")),
    )
    monkeypatch.setattr(
        utils, "_get_accounted_workflow_cpu_milliseconds", mock.Mock(return_value=1234)
    )
    monkeypatch.setattr(utils, "_lock_workflow_resource", mock.Mock(return_value=None))

    workflow = SimpleNamespace(id_="workflow-1")

    assert update_workflow_cpu_quota(workflow) == 0
    assert update_workflow_cpu_quota(workflow, override_policy_checks=True) == 1234
    assert session.add.call_args[0][0].quota_used == 1234
    session.commit.assert_called_once()


def test_update_workflows_cpu_quota_passes_override_policy_checks(monkeypatch):
    """Test CPU quota cronjob forwards override flags to workflow updates."""
    session = mock.MagicMock()
    workflow_query = mock.MagicMock()
    workflow_query.options.return_value.all.return_value = [
        SimpleNamespace(id_="workflow-1"),
        SimpleNamespace(id_="workflow-2"),
    ]
    session.query.return_value = workflow_query
    timer = mock.MagicMock()

    monkeypatch.setattr(database, "Session", session)
    monkeypatch.setattr(utils, "Timer", mock.Mock(return_value=timer))
    update_workflow_cpu_quota_mock = mock.Mock()
    monkeypatch.setattr(
        utils, "update_workflow_cpu_quota", update_workflow_cpu_quota_mock
    )

    update_workflows_cpu_quota(override_policy_checks=True)

    assert session.expunge.call_count == 2
    update_workflow_cpu_quota_mock.assert_has_calls(
        [
            mock.call(
                workflow_query.options.return_value.all.return_value[0],
                override_policy_checks=True,
            ),
            mock.call(
                workflow_query.options.return_value.all.return_value[1],
                override_policy_checks=True,
            ),
        ]
    )
    assert timer.count_event.call_count == 2


def test_update_users_cpu_quota_override_bypasses_policy_gate(monkeypatch):
    """Test manual user CPU quota refresh bypasses the policy gate."""
    session = mock.MagicMock()
    ur_query = mock.MagicMock()
    ur_query.filter_by.return_value.filter_by.return_value.all.return_value = []
    session.query.return_value = ur_query
    user = SimpleNamespace(id_="user-1")

    monkeypatch.setattr(database, "Session", session)
    monkeypatch.setattr(utils, "should_skip_quota_update", mock.Mock(return_value=True))
    monkeypatch.setattr(
        utils,
        "get_default_quota_resource",
        mock.Mock(return_value=SimpleNamespace(id_="cpu")),
    )
    monkeypatch.setattr(utils, "Timer", mock.Mock())

    # Policy gate active: without the override the refresh is skipped entirely,
    # before any database query is issued.
    assert update_users_cpu_quota(user=user) is None
    session.query.assert_not_called()

    # The override bypasses the gate and refreshes from the CPU quota rows.
    update_users_cpu_quota(user=user, override_policy_checks=True)

    session.query.assert_called_once()
    assert session.query.call_args.args[0] is UserResource.user_id
    ur_query.filter_by.assert_called_once_with(resource_id="cpu")
    ur_query.filter_by.return_value.filter_by.assert_called_once_with(user_id="user-1")


def test_update_users_cpu_quota_bulk_drives_from_quota_rows(monkeypatch):
    """Bulk CPU quota maintenance scans CPU quota rows, not the whole user table.

    Driving from ``UserResource`` still includes accounts not yet linked to
    an identity, since every account has a quota row, while avoiding a full
    ``user_`` table scan and a per-account quota lookup.
    """
    session = mock.MagicMock()
    quota_rows = [
        SimpleNamespace(user_id="jwt-user", quota_used=None),
        SimpleNamespace(user_id="legacy-user", quota_used=None),
    ]
    ur_query = mock.MagicMock()
    ur_query.filter_by.return_value.all.return_value = quota_rows
    # Each row falls into the no-active-window branch, which sums workflow CPU.
    sum_query = mock.MagicMock()
    sum_query.filter.return_value.join.return_value.filter.return_value.scalar.return_value = (
        42
    )
    session.query.side_effect = [ur_query, sum_query, sum_query]
    timer = mock.MagicMock()

    monkeypatch.setattr(database, "Session", session)
    monkeypatch.setattr(
        utils,
        "get_default_quota_resource",
        mock.Mock(return_value=SimpleNamespace(id_="cpu")),
    )
    monkeypatch.setattr(utils, "Timer", mock.Mock(return_value=timer))
    monkeypatch.setattr(utils, "_advance_user_cpu_quota_period_if_needed", mock.Mock())
    monkeypatch.setattr(
        utils,
        "_get_current_user_cpu_quota_period_start_at",
        mock.Mock(return_value=None),
    )
    rows_by_user = {row.user_id: row for row in quota_rows}
    lock_user_resource = mock.Mock(
        side_effect=lambda user_id, resource_id: rows_by_user[user_id]
    )
    monkeypatch.setattr(utils, "_lock_user_resource", lock_user_resource)

    update_users_cpu_quota(override_policy_checks=True)

    # Driven from the CPU ``UserResource`` rows, each locked in its turn...
    assert session.query.call_args_list[0].args[0] is UserResource.user_id
    assert lock_user_resource.call_args_list == [
        mock.call("jwt-user", "cpu"),
        mock.call("legacy-user", "cpu"),
    ]
    ur_query.filter_by.assert_called_once_with(resource_id="cpu")
    # ...and never from a full ``user_`` table scan (identity check avoids
    # evaluating SQLAlchemy expression equality).
    queried_models = [call.args[0] for call in session.query.call_args_list]
    assert not any(model is User for model in queried_models)
    # Both quota rows were updated and the timer advanced once each.
    assert [row.quota_used for row in quota_rows] == [42, 42]
    assert timer.count_event.call_count == 2


def test_change_key_rotates_every_encrypted_column(db, session):
    """Key rotation covers every encrypted secret column."""
    old_key = f"old-{uuid4()}"
    new_key = db_config.DB_SECRET_KEY
    webhook_value = f"webhook-{uuid4()}"
    session_value = f"session-{uuid4()}"

    try:
        # The package-scoped test database retains rows created by earlier
        # tests. Key rotation assumes one current key across the database, so
        # isolate the encrypted columns before creating old-key fixtures.
        session.query(InteractiveSession).delete(synchronize_session=False)
        session.query(User).update(
            {
                "gitlab_webhook_secret": None,
                "gitlab_webhook_secret_digest": None,
            },
            synchronize_session=False,
        )
        session.commit()
        db_config.DB_SECRET_KEY = old_key
        user = User(
            email=f"{uuid4()}@reana.io",
            gitlab_webhook_secret=webhook_value,
        )
        session.add(user)
        session.flush()
        interactive_session = InteractiveSession(
            name=f"session-{uuid4()}",
            path=f"/sessions/{uuid4()}",
            owner_id=user.id_,
            session_secret=session_value,
        )
        session.add(interactive_session)
        session.commit()
        ids = (user.id_, interactive_session.id_)
        session.expunge_all()

        db_config.DB_SECRET_KEY = new_key
        change_key_encrypted_columns(old_key)
        session.expunge_all()

        assert session.query(User).filter_by(
            id_=ids[0]
        ).one().gitlab_webhook_secret == (webhook_value)
        assert (
            session.query(InteractiveSession).filter_by(id_=ids[1]).one().session_secret
            == session_value
        )
    finally:
        db_config.DB_SECRET_KEY = new_key


def test_change_key_raises_actionable_error_on_undecryptable_secret(db, session):
    """A secret undecryptable under either key must fail loudly, not silently.

    Prior to the Task 4.2 fix (PR269-11), this test reproduced the ordinary
    TOCTOU race -- a secret written under the *new* key before rotation ran
    -- and asserted it raised. That is no longer the expected behaviour: the
    fix makes ``change_key_encrypted_columns`` try each value under
    ``old_key`` first and silently accept it if it instead decrypts under
    ``new_key``, since that means a concurrent writer already rotated it
    correctly. See ``test_change_key_recovers_from_concurrent_new_key_write``
    below for that now-passing race scenario, and for proof that a second
    call is not needed to make it succeed.

    What must still raise is a secret that decrypts under *neither* key --
    e.g. genuine data corruption, or ciphertext from some unrelated key --
    which this test reproduces by writing a secret under a third key that is
    neither ``old_key`` nor ``new_key``. Decrypting it here must not surface
    as a raw sqlalchemy_utils padding/decode error -- it should be a clear,
    actionable RuntimeError telling the operator what happened, and it must
    not silently corrupt the row.
    """
    old_key = f"old-{uuid4()}"
    new_key = db_config.DB_SECRET_KEY
    third_key = f"third-{uuid4()}"
    corrupted_user_email = f"{uuid4()}@reana.io"

    try:
        session.query(InteractiveSession).delete(synchronize_session=False)
        session.query(User).update(
            {
                "gitlab_webhook_secret": None,
                "gitlab_webhook_secret_digest": None,
            },
            synchronize_session=False,
        )
        session.commit()

        # A secret encrypted under neither old_key nor new_key at all --
        # undecryptable under both, by construction.
        db_config.DB_SECRET_KEY = third_key
        corrupted_user = User(
            email=corrupted_user_email,
            gitlab_webhook_secret=f"webhook-{uuid4()}",
        )
        session.add(corrupted_user)
        session.commit()
        corrupted_id = corrupted_user.id_
        session.expunge_all()

        db_config.DB_SECRET_KEY = new_key
        with pytest.raises(RuntimeError, match="genuine data corruption"):
            change_key_encrypted_columns(old_key)

        # The corrupted row must be untouched, not silently overwritten.
        db_config.DB_SECRET_KEY = third_key
        session.expunge_all()
        assert (
            session.query(User).filter_by(id_=corrupted_id).one().gitlab_webhook_secret
            is not None
        )
    finally:
        db_config.DB_SECRET_KEY = new_key
        # corrupted_user's secret is still undecryptable under new_key --
        # leaving it would make every later test that reads all users'
        # gitlab_webhook_secret hit the same decode error this test exists
        # to catch. Clear it under the key it was actually written with so
        # nothing undecryptable survives into other tests.
        db_config.DB_SECRET_KEY = third_key
        session.query(User).filter(User.email == corrupted_user_email).update(
            {
                "gitlab_webhook_secret": None,
                "gitlab_webhook_secret_digest": None,
            },
            synchronize_session=False,
        )
        session.commit()
        db_config.DB_SECRET_KEY = new_key


def test_change_key_recovers_from_concurrent_new_key_write(db, session):
    """Retry-safety: a row raced by a live writer mid-rotation must not wedge.

    Reproduces the exact scenario PR269-11 fixes: while rotation is running,
    a live reana-server process (already deployed with the new key, as the
    runbook requires) renews a webhook secret for a row rotation has not yet
    reached -- that row is now already encrypted under ``new_key``. Before
    the fix, rotation reading that row under ``old_key`` would raise, and
    every retry would hit the exact same row and fail identically forever,
    since retrying re-reads the same now-new-key-encrypted ciphertext under
    ``old_key`` again. The fix makes each value tried under ``old_key``
    first, falling back to ``new_key`` (and skipping silently) on failure,
    so this is no longer a dead end.

    Uses the same real-Postgres, real-thread race pattern as
    ``test_initialise_default_resources_converges_across_sessions`` in
    ``tests/test_models.py`` (an independent ``sessionmaker`` session racing
    the test's own session against actual Postgres), but coordinated via a
    reusable two-phase ``Barrier`` instead of a ``before_flush`` listener,
    since ``change_key_encrypted_columns`` has no flush to hook during its
    read phase. ``change_key_encrypted_columns`` accepts a private
    ``_after_ids_fetched`` test hook for exactly this: it is invoked once
    rotation has fetched the ids to rotate but before it reads any row's
    value, which is the precise window the race needs to land in.
    """
    old_key = f"old-{uuid4()}"
    new_key = db_config.DB_SECRET_KEY
    racing_user_email = f"{uuid4()}@reana.io"
    old_webhook_value = f"old-webhook-{uuid4()}"
    new_webhook_value = f"new-webhook-{uuid4()}"

    independent_session_factory = sessionmaker(bind=database.engine)
    # Reused for two rendezvous points (a threading.Barrier resets itself
    # once every party has passed through, so it is safe to await twice):
    #   1. rotation has captured its id list -> safe for the writer to write
    #   2. the writer's write is committed -> safe for rotation to read rows
    race_barrier = Barrier(2)

    def live_server_write():
        """Simulate reana-server renewing this secret mid-rotation."""
        race_barrier.wait(timeout=10)  # (1) wait for rotation's id list
        worker_session = independent_session_factory()
        try:
            db_config.DB_SECRET_KEY = new_key
            worker_session.query(User).filter_by(id_=racing_id).update(
                {
                    "gitlab_webhook_secret": new_webhook_value,
                    "gitlab_webhook_secret_digest": compute_lookup_digest(
                        new_webhook_value
                    ),
                },
                synchronize_session=False,
            )
            worker_session.commit()
        finally:
            worker_session.close()
        race_barrier.wait(timeout=10)  # (2) tell rotation the write landed

    def rotation_sync_hook():
        """Rendezvous (1) then (2), matching ``live_server_write``'s two waits."""
        race_barrier.wait(timeout=10)  # (1) id list captured -> writer may write
        race_barrier.wait(timeout=10)  # (2) writer's write landed -> safe to read

    def run_rotation():
        return change_key_encrypted_columns(
            old_key, _after_ids_fetched=rotation_sync_hook
        )

    try:
        session.query(InteractiveSession).delete(synchronize_session=False)
        session.query(User).update(
            {
                "gitlab_webhook_secret": None,
                "gitlab_webhook_secret_digest": None,
            },
            synchronize_session=False,
        )
        session.commit()

        # The row rotation will race: written under old_key, like any
        # ordinary pre-rotation secret.
        db_config.DB_SECRET_KEY = old_key
        racing_user = User(
            email=racing_user_email, gitlab_webhook_secret=old_webhook_value
        )
        session.add(racing_user)
        session.commit()
        racing_id = racing_user.id_
        session.expunge_all()
        db_config.DB_SECRET_KEY = new_key

        with ThreadPoolExecutor(max_workers=2) as executor:
            rotation_future = executor.submit(run_rotation)
            writer_future = executor.submit(live_server_write)
            writer_future.result(timeout=10)
            rotation_future.result(timeout=10)

        # The race must not have raised: the row is already correctly
        # encrypted under new_key (by the concurrent writer) and rotation
        # must have silently left it alone rather than erroring.
        db_config.DB_SECRET_KEY = new_key
        session.expunge_all()
        assert (
            session.query(User).filter_by(id_=racing_id).one().gitlab_webhook_secret
            == new_webhook_value
        )

        # Retry-safety is the actual regression guard: a second call, run
        # after the race window has closed, must also complete without
        # raising and without disturbing the already-correct value. Before
        # the fix, this exact row would have failed identically on every
        # retry forever.
        change_key_encrypted_columns(old_key)
        session.expunge_all()
        assert (
            session.query(User).filter_by(id_=racing_id).one().gitlab_webhook_secret
            == new_webhook_value
        )
    finally:
        # Deleting racing_user outright would hit the FK from its
        # auto-created UserResource quota rows; clearing the secret (like
        # the other change_key_* tests' cleanup) is enough to keep it from
        # affecting later tests that read every user's gitlab_webhook_secret.
        db_config.DB_SECRET_KEY = new_key
        session.query(User).filter(User.email == racing_user_email).update(
            {
                "gitlab_webhook_secret": None,
                "gitlab_webhook_secret_digest": None,
            },
            synchronize_session=False,
        )
        session.commit()


def test_change_key_locks_each_value_before_reencrypting(monkeypatch):
    """Rotation must lock a row before its plaintext is read and rewritten."""
    fake_session = mock.MagicMock()
    user_ids_query = mock.MagicMock()
    session_ids_query = mock.MagicMock()
    value_query = mock.MagicMock()
    update_query = mock.MagicMock()
    user_id = uuid4()

    user_ids_query.filter.return_value = user_ids_query
    user_ids_query.all.return_value = [SimpleNamespace(id_=user_id)]
    session_ids_query.filter.return_value = session_ids_query
    session_ids_query.all.return_value = []
    value_query.filter.return_value = value_query
    value_query.with_for_update.return_value = value_query
    value_query.scalar.return_value = "old-webhook-secret"
    update_query.filter.return_value = update_query
    fake_session.query.side_effect = [
        user_ids_query,
        session_ids_query,
        value_query,
        update_query,
    ]
    monkeypatch.setattr(database, "Session", fake_session)
    monkeypatch.setattr(db_config, "DB_SECRET_KEY", "new-key")

    change_key_encrypted_columns("old-key")

    value_query.with_for_update.assert_called_once_with()
    update_query.update.assert_called_once_with(
        {"gitlab_webhook_secret": "old-webhook-secret"}
    )
    fake_session.commit.assert_called_once_with()


def test_update_users_cpu_quota_periodic_path_loads_only_needed_fields(monkeypatch):
    """Test periodic CPU refresh avoids loading heavy workflow columns."""
    session = mock.MagicMock()
    user_resource_query = mock.MagicMock()
    workflow_query = mock.MagicMock()
    timer = mock.MagicMock()
    user = SimpleNamespace(id_="user-1")
    user_resource_quota = SimpleNamespace(
        user_id="user-1",
        quota_period_months=3,
        quota_period_start_at=datetime(2026, 4, 1, 0, 0, 0),
        quota_used=0,
    )
    workflows = [SimpleNamespace(id_="wf-1"), SimpleNamespace(id_="wf-2")]

    user_resource_query.filter_by.return_value.filter_by.return_value.all.return_value = [
        user_resource_quota
    ]
    workflow_query.filter_by.return_value.all.return_value = workflows
    session.query.side_effect = [user_resource_query, workflow_query]

    monkeypatch.setattr(database, "Session", session)
    monkeypatch.setattr(
        utils,
        "get_default_quota_resource",
        mock.Mock(return_value=SimpleNamespace(id_="cpu")),
    )
    monkeypatch.setattr(utils, "Timer", mock.Mock(return_value=timer))
    monkeypatch.setattr(
        utils, "_advance_user_cpu_quota_period_if_needed", mock.Mock(return_value=False)
    )
    monkeypatch.setattr(
        utils,
        "_get_current_user_cpu_quota_period_start_at",
        mock.Mock(return_value=datetime(2026, 4, 1, 0, 0, 0)),
    )
    monkeypatch.setattr(
        utils,
        "_get_accounted_workflow_cpu_milliseconds",
        mock.Mock(side_effect=[100, 200]),
    )
    monkeypatch.setattr(
        utils, "_lock_user_resource", mock.Mock(return_value=user_resource_quota)
    )

    update_users_cpu_quota(user=user, override_policy_checks=True)

    workflow_columns = session.query.call_args_list[1].args
    assert [column.key for column in workflow_columns] == [
        "run_started_at",
        "run_finished_at",
        "run_stopped_at",
    ]
    workflow_query.filter_by.assert_called_once_with(owner_id="user-1")
    assert user_resource_quota.quota_used == 300
    session.commit.assert_called_once()
    timer.count_event.assert_called_once()


def test_update_workflows_disk_quota_passes_override_policy_checks(monkeypatch):
    """Test disk quota cronjob forwards override flags to workflow updates."""
    session = mock.MagicMock()
    workflow_query = mock.MagicMock()
    workflow_query.options.return_value.all.return_value = [
        SimpleNamespace(id_="workflow-1")
    ]
    session.query.return_value = workflow_query
    timer = mock.MagicMock()
    store_workflow_disk_quota_mock = mock.Mock()

    monkeypatch.setattr(database, "Session", session)
    monkeypatch.setattr(utils, "Timer", mock.Mock(return_value=timer))
    monkeypatch.setattr(
        utils, "store_workflow_disk_quota", store_workflow_disk_quota_mock
    )

    update_workflows_disk_quota(override_policy_checks=True)

    session.expunge.assert_called_once_with(
        workflow_query.options.return_value.all.return_value[0]
    )
    store_workflow_disk_quota_mock.assert_called_once_with(
        workflow_query.options.return_value.all.return_value[0],
        override_policy_checks=True,
    )
    timer.count_event.assert_called_once()


def test_store_workflow_disk_quota_override_bypasses_policy_gates(monkeypatch):
    """Test manual disk quota refresh still reads workspace usage with override."""
    session = mock.MagicMock()
    workflow_resource_query = mock.MagicMock()
    workflow_resource = SimpleNamespace(quota_used=1)
    workflow_resource_query.filter_by.return_value.one_or_none.return_value = (
        workflow_resource
    )
    session.query.return_value = workflow_resource_query

    monkeypatch.setattr(database, "Session", session)
    monkeypatch.setattr(utils, "PERIODIC_RESOURCE_QUOTA_UPDATE_POLICY", False)
    monkeypatch.setattr(utils, "WORKFLOW_TERMINATION_QUOTA_UPDATE_POLICY", [])
    monkeypatch.setattr(
        utils,
        "get_default_quota_resource",
        mock.Mock(return_value=SimpleNamespace(id_="disk")),
    )
    monkeypatch.setattr(
        utils,
        "get_disk_usage",
        mock.Mock(return_value=[{"size": {"raw": 294912}}]),
    )
    monkeypatch.setattr(
        utils, "_lock_workflow_resource", mock.Mock(return_value=workflow_resource)
    )

    workflow = SimpleNamespace(id_="workflow-1", workspace_path="/var/reana/workflow-1")

    utils.store_workflow_disk_quota(workflow, override_policy_checks=True)

    assert workflow_resource.quota_used == 294912
    session.commit.assert_called_once()


def _new_workflow(session, owner, name="analysis", restart_of=None):
    """Add a run of a workflow owned by ``owner``, or a restart of a run."""
    workflow = Workflow(
        id_=uuid4(),
        name=name,
        owner_id=owner.id_,
        reana_specification=[],
        type_="serial",
        logs="",
        restart=restart_of is not None,
        run_number=restart_of,
    )
    session.add(workflow)
    session.commit()
    return workflow


def _share(session, workflow, user, expired=False):
    """Share ``workflow`` with ``user``, or share it until yesterday."""
    valid_until = datetime.now() - timedelta(days=1) if expired else None
    session.add(
        UserWorkflow(
            workflow_id=workflow.id_, user_id=user.id_, valid_until=valid_until
        )
    )
    session.commit()


def _new_users(session, count):
    """Add ``count`` users."""
    users = [User(email=f"{uuid4()}@reana.io") for _ in range(count)]
    session.add_all(users)
    session.commit()
    return users


def test_get_workflow_with_uuid_or_name_prefers_own_workflows(session, new_user):
    """Resolve a name to the user's own workflows whenever there are any."""
    own = _new_workflow(session, new_user)
    other_user = User(email=f"{uuid4()}@reana.io")
    session.add(other_user)
    session.commit()
    shared_runs = [_new_workflow(session, other_user) for _ in range(3)]
    for shared in shared_runs:
        _share(session, shared, new_user)

    user_uuid = str(new_user.id_)
    assert _get_workflow_with_uuid_or_name("analysis", user_uuid, True) == own
    assert _get_workflow_with_uuid_or_name("analysis.1", user_uuid, True) == own
    with pytest.raises(ValueError):
        _get_workflow_with_uuid_or_name("analysis.3", user_uuid, True)
    assert (
        _get_workflow_with_uuid_or_name(str(shared_runs[0].id_), user_uuid, True)
        == shared_runs[0]
    )


def test_get_workflow_with_uuid_or_name_resolves_shared_workflows(session, new_user):
    """Resolve a name to a shared workflow when the user has none of that name."""
    owner = User(email=f"{uuid4()}@reana.io")
    session.add(owner)
    session.commit()
    runs = [_new_workflow(session, owner) for _ in range(2)]
    for run in runs:
        _share(session, run, new_user)

    user_uuid = str(new_user.id_)
    assert _get_workflow_with_uuid_or_name("analysis", user_uuid, True) == runs[1]
    assert _get_workflow_with_uuid_or_name("analysis.1", user_uuid, True) == runs[0]
    with pytest.raises(ValueError):
        _get_workflow_with_uuid_or_name("analysis", user_uuid)


def test_get_workflow_with_uuid_or_name_reports_ambiguous_shares(session, new_user):
    """Report workflows of the same name shared by several users."""
    owners = [User(email=f"{uuid4()}@reana.io") for _ in range(2)]
    session.add_all(owners)
    session.commit()
    workflows = [_new_workflow(session, owner) for owner in owners]
    for workflow in workflows:
        _share(session, workflow, new_user)

    user_uuid = str(new_user.id_)
    for name in ("analysis", "analysis.1"):
        with pytest.raises(ValueError, match="several users"):
            _get_workflow_with_uuid_or_name(name, user_uuid, True)
    for workflow in workflows:
        assert (
            _get_workflow_with_uuid_or_name(str(workflow.id_), user_uuid, True)
            == workflow
        )


def test_get_workflow_with_uuid_or_name_reports_shares_of_other_runs(session, new_user):
    """Report a name shared by several users, whatever run number is given."""
    first_owner, second_owner = _new_users(session, 2)
    first_run = _new_workflow(session, first_owner)
    _new_workflow(session, second_owner)
    second_run = _new_workflow(session, second_owner)
    restart = _new_workflow(session, first_owner, restart_of="1")
    for workflow in (first_run, second_run, restart):
        _share(session, workflow, new_user)

    user_uuid = str(new_user.id_)
    for name in ("analysis", "analysis.", "analysis.1", "analysis.2", "analysis.1.1"):
        with pytest.raises(ValueError, match="several users"):
            _get_workflow_with_uuid_or_name(name, user_uuid, True)


def test_get_workflow_with_uuid_or_name_ignores_expired_shares(session, new_user):
    """Resolve names among active shares only."""
    first_owner, second_owner = _new_users(session, 2)
    first_run, second_run = [_new_workflow(session, first_owner) for _ in range(2)]
    _share(session, first_run, new_user)
    _share(session, second_run, new_user, expired=True)
    _share(session, _new_workflow(session, second_owner), new_user, expired=True)

    user_uuid = str(new_user.id_)
    assert _get_workflow_with_uuid_or_name("analysis", user_uuid, True) == first_run
    assert _get_workflow_with_uuid_or_name("analysis.1", user_uuid, True) == (first_run)
    with pytest.raises(ValueError, match="does not exist"):
        _get_workflow_with_uuid_or_name("analysis.2", user_uuid, True)


def test_get_workflow_with_uuid_or_name_resolves_shared_restarts(session, new_user):
    """Resolve restarted runs, which own runs of the same name hide."""
    (owner,) = _new_users(session, 1)
    run = _new_workflow(session, owner)
    restart = _new_workflow(session, owner, restart_of="1")
    for workflow in (run, restart):
        _share(session, workflow, new_user)

    user_uuid = str(new_user.id_)
    for name in ("analysis", "analysis.", "analysis.1.1"):
        assert _get_workflow_with_uuid_or_name(name, user_uuid, True) == restart
    assert _get_workflow_with_uuid_or_name("analysis.1", user_uuid, True) == run

    own = _new_workflow(session, new_user)
    for name in ("analysis", "analysis.", "analysis.1"):
        assert _get_workflow_with_uuid_or_name(name, user_uuid, True) == own
    with pytest.raises(ValueError, match="REANA_WORKON is set to analysis.1.1, but"):
        _get_workflow_with_uuid_or_name("analysis.1.1", user_uuid, True)


def test_get_workflow_with_uuid_or_name_prefers_own_over_several_shares(
    session, new_user
):
    """Resolve to own workflows even when several users share the name."""
    own = _new_workflow(session, new_user)
    for owner in _new_users(session, 2):
        for _ in range(2):
            _share(session, _new_workflow(session, owner), new_user)

    user_uuid = str(new_user.id_)
    for name in ("analysis", "analysis.", "analysis.1"):
        assert _get_workflow_with_uuid_or_name(name, user_uuid, True) == own
    with pytest.raises(ValueError, match="does not exist"):
        _get_workflow_with_uuid_or_name("analysis.2", user_uuid, True)


def _quota_used(session, model, resource_type, **keys):
    """Return the committed quota usage of a user or a workflow, if any."""
    resource = get_default_quota_resource(resource_type.name)
    session.expire_all()
    row = session.query(model).filter_by(resource_id=resource.id_, **keys).one_or_none()
    return row.quota_used if row else None


def _in_own_session(function):
    """Run ``function`` with the thread's own database session, then close it."""
    try:
        return function()
    finally:
        database.Session.remove()


def test_quota_updates_can_join_the_callers_transaction(session, new_user):
    """Flush quota updates into the caller's transaction when asked to."""
    workflow = _new_workflow(session, new_user)
    user_disk = _quota_used(
        session, UserResource, ResourceType.disk, user_id=new_user.id_
    )
    user_cpu = _quota_used(
        session, UserResource, ResourceType.cpu, user_id=new_user.id_
    )
    workflow.run_started_at = datetime.now() - timedelta(seconds=10)
    workflow.run_finished_at = datetime.now()

    store_workflow_disk_quota(
        workflow, disk_bytes=123, override_policy_checks=True, commit=False
    )
    update_users_disk_quota(new_user, override_policy_checks=True, commit=False)
    update_workflow_cpu_quota(workflow, override_policy_checks=True, commit=False)
    update_users_cpu_quota(new_user, override_policy_checks=True, commit=False)
    disk = get_default_quota_resource(ResourceType.disk.name)
    assert (
        session.query(WorkflowResource.quota_used)
        .filter_by(workflow_id=workflow.id_, resource_id=disk.id_)
        .scalar()
        == 123
    )

    session.rollback()

    assert (
        _quota_used(
            session, WorkflowResource, ResourceType.disk, workflow_id=workflow.id_
        )
        is None
    )
    assert (
        _quota_used(
            session, WorkflowResource, ResourceType.cpu, workflow_id=workflow.id_
        )
        is None
    )
    assert (
        _quota_used(session, UserResource, ResourceType.disk, user_id=new_user.id_)
        == user_disk
    )
    assert (
        _quota_used(session, UserResource, ResourceType.cpu, user_id=new_user.id_)
        == user_cpu
    )


def test_store_workflow_disk_quota_stores_bytes_measured_by_caller(
    session, new_user, monkeypatch
):
    """Store the caller's measurement as it is, for a new and an existing row."""
    workflow = _new_workflow(session, new_user)
    monkeypatch.setattr(
        utils, "get_disk_usage_or_zero", mock.Mock(side_effect=AssertionError)
    )

    store_workflow_disk_quota(workflow, disk_bytes=4096, override_policy_checks=True)
    assert (
        _quota_used(
            session, WorkflowResource, ResourceType.disk, workflow_id=workflow.id_
        )
        == 4096
    )
    store_workflow_disk_quota(workflow, disk_bytes=1024, override_policy_checks=True)
    assert (
        _quota_used(
            session, WorkflowResource, ResourceType.disk, workflow_id=workflow.id_
        )
        == 1024
    )

    with pytest.raises(ValueError):
        store_workflow_disk_quota(
            workflow, bytes_to_sum=1, disk_bytes=1, override_policy_checks=True
        )


def test_store_workflow_disk_quota_measures_before_locking(monkeypatch):
    """Measure the workspace before locking the workflow's quota row."""
    calls = mock.Mock()
    calls.measure.return_value = 2048
    calls.lock.return_value = SimpleNamespace(quota_used=0)
    monkeypatch.setattr(database, "Session", mock.MagicMock())
    monkeypatch.setattr(
        utils,
        "get_default_quota_resource",
        mock.Mock(return_value=SimpleNamespace(id_="disk")),
    )
    monkeypatch.setattr(utils, "get_disk_usage_or_zero", calls.measure)
    monkeypatch.setattr(utils, "_lock_workflow_resource", calls.lock)

    workflow = SimpleNamespace(id_="workflow-1", workspace_path="/var/reana/workflow-1")
    store_workflow_disk_quota(workflow, override_policy_checks=True)

    assert [call[0] for call in calls.mock_calls] == ["measure", "lock"]
    assert calls.lock.return_value.quota_used == 2048


def test_concurrent_user_disk_updates_add_up(session, new_user):
    """Apply concurrent updates of a user's disk usage one after the other."""
    user_disk = _quota_used(
        session, UserResource, ResourceType.disk, user_id=new_user.id_
    )
    user = SimpleNamespace(id_=new_user.id_)

    update_users_disk_quota(
        user, bytes_to_sum=100, override_policy_checks=True, commit=False
    )
    with ThreadPoolExecutor(max_workers=1) as executor:
        other = executor.submit(
            _in_own_session,
            lambda: update_users_disk_quota(
                user, bytes_to_sum=50, override_policy_checks=True
            ),
        )
        try:
            with pytest.raises(FuturesTimeoutError):
                other.result(timeout=0.5)
            session.commit()
        finally:
            # Release the locks if the test failed, so that the thread ends.
            session.rollback()
        other.result(timeout=10)

    assert (
        _quota_used(session, UserResource, ResourceType.disk, user_id=new_user.id_)
        == user_disk + 150
    )


def test_concurrent_workflow_terminations_sum_user_disk_usage(session, new_user):
    """Recalculate a user's disk usage after a concurrent recalculation ends."""
    first = _new_workflow(session, new_user)
    second = _new_workflow(session, new_user)
    user = SimpleNamespace(id_=new_user.id_)
    second_workflow = SimpleNamespace(id_=second.id_, workspace_path="unused")

    store_workflow_disk_quota(
        first, disk_bytes=100, override_policy_checks=True, commit=False
    )
    update_users_disk_quota(user, override_policy_checks=True, commit=False)

    def terminate_second():
        store_workflow_disk_quota(
            second_workflow, disk_bytes=50, override_policy_checks=True
        )
        update_users_disk_quota(user, override_policy_checks=True)

    with ThreadPoolExecutor(max_workers=1) as executor:
        other = executor.submit(_in_own_session, terminate_second)
        try:
            with pytest.raises(FuturesTimeoutError):
                other.result(timeout=0.5)
            session.commit()
        finally:
            # Release the locks if the test failed, so that the thread ends.
            session.rollback()
        other.result(timeout=10)

    assert (
        _quota_used(session, UserResource, ResourceType.disk, user_id=new_user.id_)
        == 150
    )


def test_periodic_cpu_usage_counts_workflows_ended_by_others(session, new_user):
    """Count a workflow that another transaction ended after it was loaded."""
    cpu = get_default_quota_resource(ResourceType.cpu.name)
    quota = (
        session.query(UserResource)
        .filter_by(user_id=new_user.id_, resource_id=cpu.id_)
        .one()
    )
    quota.quota_period_months = 1
    quota.quota_period_start_at = datetime.utcnow() - timedelta(days=1)
    workflow = _new_workflow(session, new_user)
    workflow.run_started_at = datetime.now() - timedelta(minutes=1)
    session.commit()
    workflow_id = workflow.id_
    ended_at = workflow.run_started_at + timedelta(seconds=7)
    assert workflow.run_finished_at is None

    def end_workflow():
        ended = database.Session.query(Workflow).filter_by(id_=workflow_id).one()
        ended.run_finished_at = ended_at
        database.Session.commit()

    with ThreadPoolExecutor(max_workers=1) as executor:
        executor.submit(_in_own_session, end_workflow).result(timeout=10)
    update_users_cpu_quota(user=new_user, override_policy_checks=True, commit=False)
    session.commit()

    assert (
        _quota_used(session, UserResource, ResourceType.cpu, user_id=new_user.id_)
        == 7000
    )
