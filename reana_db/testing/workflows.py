# -*- coding: utf-8 -*-
#
# This file is part of REANA.
# Copyright (C) 2026 CERN.
#
# REANA is free software; you can redistribute it and/or modify it
# under the terms of the MIT License; see LICENSE file for more details.

"""Workflow helpers for tests of REANA components."""


def force_workflow_status(workflow, status):
    """Put a workflow into any status for a test, bypassing the checks.

    The assignment is marked as REANA-DB's own, so that the status guard lets
    it through. No transition is checked; times, retention rules and quotas are
    left as they are, and nothing is committed.

    :param workflow: Workflow whose status to set.
    :param status: New status.
    :return: The workflow.
    """
    from reana_db.models import _marked_status_assignment

    with _marked_status_assignment(workflow):
        workflow.status = status
    return workflow
