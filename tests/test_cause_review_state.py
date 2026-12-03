"""收束核对是否触发：布尔结果与原因必须成对给出，便于事后解释。"""
from src.agent.aiops.strategies import investigation as module


def check(**overrides):
    base = dict(correction=None, failure=None, cause_sets={'code': ['ev-1']},
                claimed_cause=False, has_plan=False, next_check_error=False,
                kind='localized_fault', identity_conflicts=[])
    base.update(overrides)
    return module.cause_review_state(**base)


def test_complete_chain_without_pending_plan_requests_the_review():
    assert check() == (True, 'requested')


def test_missing_chain_is_reported_as_such():
    assert check(cause_sets={}) == (False, 'no_complete_chain')


def test_a_chain_that_is_one_piece_short_still_earns_a_review():
    gaps = [{'code': 'configuration_value_rejected', 'service': 'app', 'missing': ['入口日志']}]
    assert check(cause_sets={}, gaps=gaps) == (True, 'near_complete_chain')


def test_an_intended_check_runs_before_the_one_terminal_review():
    assert check(next_check_error=True) == (False, 'next_check_first')


def test_pending_plan_blocks_the_review():
    assert check(has_plan=True) == (False, 'plan_pending')


def test_a_claimed_cause_with_a_pending_plan_still_gets_reviewed():
    assert check(has_plan=True, claimed_cause=True) == (True, 'requested')


def test_review_runs_at_most_once():
    assert check(correction={'status': 'requested', 'phase': 'confirm'}) == (False, 'already_reviewed')


def test_the_gap_review_does_not_consume_the_confirmation_review():
    gap = {'status': 'requested', 'phase': 'gap'}
    # 补证后链仍未齐：不再追问第二次
    assert check(correction=gap, cause_sets={}) == (False, 'already_reviewed')
    # 补证后链已齐：仍可做一次确认核对
    assert check(correction=gap) == (True, 'requested')


def test_confirmed_and_failed_runs_are_skipped_with_their_own_reason():
    assert check(kind='confirmed_cause') == (False, 'already_confirmed')
    assert check(failure={'code': 'timeout'}) == (False, 'investigation_failure')
    assert check(identity_conflicts=[{'id': 'h1'}]) == (False, 'candidate_identity_conflict')
