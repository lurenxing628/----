"""Persisted algorithm selection, independent of the user's viewing reference."""

from core.services.workbench.facts.candidate_values import corrupt

from .decision_selection_explanation import selection_explanation, unselected_explanation

#: 主方向赢家是另一个候选时，它与推荐候选的关系（``run/solve_selection._primary_winner_relation``）。
_OTHER_WINNER_RELATIONS = ("broader_coverage", "tied", "strictly_better")


def check_selection_facts(selection):
    """A saved selection's strategy cards relate the primary objective winner
    (``objective_winners[primary_objective]``) to the recommendation: no winner is ``unavailable``, the recommended
    candidate itself ``same_candidate``, another candidate one of ``_OTHER_WINNER_RELATIONS``. The rush card has a
    cut-point conclusion other than ``unavailable`` exactly when it produced a plan. Both stored copies of a selection
    (the receipt and the decision header) are read through this one check."""
    cards = selection["strategy_cards"]
    if cards is None:
        return
    winner = selection["objective_winners"][selection["primary_objective"]]
    relation = cards["primary_winner_relation"]
    if winner is None:
        allowed = ("unavailable",)
    elif winner == selection["selected_candidate_ref"]:
        allowed = ("same_candidate",)
    else:
        allowed = _OTHER_WINNER_RELATIONS
    rush = cards["rush_minimal_shift"]
    if relation not in allowed or rush["available"] != (rush["cut_status"] != "unavailable"):
        corrupt()


def selection_basis(saved, candidates):
    """The business-objective selection a run saved with its candidates (``saved``, None while it has none).

    Queued, running and failed runs saved no candidates and no selection yet.
    """
    if saved is None:
        if candidates:
            corrupt()
        return _unselected_basis()
    by_ref = {row["candidate_ref"]: row for row in candidates}
    selected = saved["selected_candidate_ref"]
    if selected not in by_ref or any(
        ref is not None and ref not in by_ref for ref in saved["objective_winners"].values()
    ):
        corrupt()
    check_selection_facts(saved)
    strategy_cards = saved["strategy_cards"]
    if strategy_cards is not None:
        ref_cand = strategy_cards["default_comparison"]["reference_candidate_ref"]
        if ref_cand is not None and ref_cand not in by_ref:
            corrupt()
    result = dict(saved)
    result["explanation"] = selection_explanation(result, by_ref)
    return result


def _unselected_basis():
    return {
        "primary_objective": None,
        "target_objectives": [],
        "selected_candidate_ref": None,
        "objective_winners": {},
        "objective_winner_reasons": {},
        "objective_field_order": {},
        "selected_score": [],
        "reason_code": None,
        "scoring_scope": None,
        "evidence_state": "unavailable",
        "strategy_cards": None,
        "explanation": unselected_explanation(),
    }
