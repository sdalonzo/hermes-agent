"""``pre_session_prune`` and ``invoke_hook_checked``: a failing guard callback is visible to its caller.

``invoke_hook`` drops a raising or timed-out callback from its result list, which a fail-closed
caller would read as "no opinion". The checked form returns the failed callbacks separately.
"""

from hermes_cli.plugins import PluginManager, SHELL_UNSUPPORTED_HOOKS, VALID_HOOKS


def test_pre_session_prune_is_a_known_python_only_hook():
    assert "pre_session_prune" in VALID_HOOKS
    assert "pre_session_prune" in SHELL_UNSUPPORTED_HOOKS


def test_invoke_hook_checked_reports_a_raising_callback_beside_valid_results():
    manager = PluginManager()
    decision = {"action": "keep", "session_ids": ["s1"]}

    def good(session_ids, reason, **kwargs):
        return decision

    def bad(**kwargs):
        raise RuntimeError("ledger unavailable")

    manager._hooks["pre_session_prune"] = [good, bad]

    results, failed = manager.invoke_hook_checked(
        "pre_session_prune", session_ids=("s1",), reason="prune")

    assert results == [decision]
    assert failed == [bad]


def test_invoke_hook_checked_reports_no_failure_when_every_callback_answers():
    manager = PluginManager()
    manager._hooks["pre_session_prune"] = [lambda **kwargs: None]

    results, failed = manager.invoke_hook_checked(
        "pre_session_prune", session_ids=("s1",), reason="prune")

    assert results == [] and failed == []
