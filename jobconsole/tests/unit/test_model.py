"""Task model rules that need no database."""

import pytest

from jobconsole import model


def test_size_classes_in_order():
    assert model.SIZE_CLASSES == ("small", "medium", "large", "huge")


def test_new_task_rejects_an_unknown_size_class():
    with pytest.raises(ValueError, match="size class"):
        model.NewTask(kind="index_rebuild", name="t.i", size_class="tiny")


def test_new_task_copies_resource_keys():
    keys = ["table:1"]
    task = model.NewTask(kind="index_rebuild", name="t.i", size_class="small", resource_keys=keys)
    keys.append("table:2")
    assert task.resource_keys == ("table:1",)


@pytest.mark.parametrize("state", ["pending", "running", "paused", "succeeded", "cancelled"])
def test_known_task_states_pass(state):
    model.check_task_state(state)


def test_unknown_task_state_is_rejected():
    with pytest.raises(ValueError, match="task state"):
        model.check_task_state("done")


@pytest.mark.parametrize("state", ["running", "paused", "cancelled"])
def test_desired_states(state):
    model.check_desired_state(state)


def test_desired_state_cannot_be_succeeded():
    with pytest.raises(ValueError, match="desired state"):
        model.check_desired_state("succeeded")


def test_no_cycle_in_a_dag():
    edges = [("b", "a"), ("c", "b"), ("c", "a")]  # (task, depends_on)
    assert model.find_cycle(edges) is None


def test_finds_a_cycle():
    edges = [("b", "a"), ("c", "b"), ("a", "c")]
    cycle = model.find_cycle(edges)
    assert cycle is not None
    assert set(cycle) == {"a", "b", "c"}


def test_a_self_edge_is_a_cycle():
    assert model.find_cycle([("a", "a")]) == ["a", "a"]
