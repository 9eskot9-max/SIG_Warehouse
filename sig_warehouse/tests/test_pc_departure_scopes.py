import importlib
import sys
import types

import pytest


@pytest.fixture
def routing(monkeypatch):
    monkeypatch.setitem(sys.modules, "frappe", types.ModuleType("frappe"))
    return importlib.import_module("sig_warehouse.sig_warehouse.pc_review_routing")


def person(name, label, status="Active"):
    return types.SimpleNamespace(name=name, employee_name=label, status=status)


def setup():
    matrix = {
        "routing_version": "r1", "default_review_group": "incident",
        "review_groups": {"incident": {"reviewers": ["Reviewer", "Second Reviewer"]}},
        "employees": [
            {"employee": "R", "employee_name": "Reviewer", "pc_review_group": "incident"},
            {"employee": "S", "employee_name": "Second Reviewer", "pc_review_group": "incident"},
            {"employee": "W", "employee_name": "Worker old spelling", "pc_review_group": "incident"},
            {"employee": "L", "employee_name": "Former Employee", "pc_review_group": "incident"},
        ],
    }
    people = [person("R", "Reviewer"), person("S", "Second Reviewer"),
              person("W", "Worker corrected spelling"), person("L", "Former Employee", "Left")]
    return matrix, people


def test_departed_target_and_renamed_active_target_do_not_block_reviewers(routing):
    matrix, people = setup()
    scopes = routing.effective_scopes(matrix, people)["employees"]
    assert scopes["W"] == ["R", "S"]
    assert "L" not in scopes
    assert matrix["employees"][-1]["employee"] == "L"
    people[-1].status = "Active"
    assert routing.effective_scopes(matrix, people)["employees"]["L"] == ["R", "S"]


def test_departed_or_ambiguous_reviewer_fails_closed(routing):
    matrix, people = setup()
    people[0].status = "Left"
    with pytest.raises(ValueError, match="Reviewer"):
        routing.effective_scopes(matrix, people)
    people[0].status = "Active"
    people.append(person("OTHER", "Reviewer"))
    with pytest.raises(ValueError, match="Reviewer"):
        routing.effective_scopes(matrix, people)
