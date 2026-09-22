from __future__ import annotations
from .models import ContourQuality
from .enums import *

def coverage(expected:int|None,collected:int)->float|None:
    if expected is None: return None
    if expected==0: return 100.0 if collected==0 else None
    return round(collected/expected*100,2)

def assess_list_contour(q:ContourQuality, *, explicit_empty=False, end_confirmed=False, contradictory_count=False, parser_degraded=False)->ContourQuality:
    q.coverage_pct=coverage(q.expected_count if q.expected_count_state==ObservationState.KNOWN else None,q.collected_unique_count)
    q.structural_ambiguity=q.structural_ambiguity or parser_degraded or contradictory_count
    if not q.requested:
        q.state=ContourState.NOT_REQUESTED; q.history_eligible=False; q.history_reason="NOT_REQUESTED"; return q
    if q.access_issue:
        q.state=ContourState.PARTIAL if q.collected_unique_count else ContourState.UNKNOWN; q.history_eligible=False; q.history_reason="ACCESS_ISSUE"; return q
    complete=False
    if explicit_empty and q.collected_unique_count==0:
        complete=True; q.expected_count=0; q.expected_count_state=ObservationState.KNOWN; q.stop_reason=StopReason.EXPLICIT_EMPTY_STATE; q.completion_evidence.append("EXPLICIT_EMPTY_STATE")
    elif q.expected_count_state==ObservationState.KNOWN and q.expected_count is not None and q.collected_unique_count==q.expected_count and not (contradictory_count or parser_degraded):
        # Exact equality is required. Over-collection is a contradictory count, not success.
        complete=True; q.stop_reason=q.stop_reason or StopReason.EXPECTED_COUNT_REACHED; q.completion_evidence.append("KNOWN_EXPECTED_COUNT_REACHED")
    elif end_confirmed and not parser_degraded:
        complete=True; q.stop_reason=q.stop_reason or StopReason.END_OF_LIST_CONFIRMED; q.completion_evidence.append("END_OF_LIST_CONFIRMED")
    if complete and not q.structural_ambiguity and q.temporal_coherent:
        q.state=ContourState.COMPLETE; q.history_eligible=True; q.history_reason="COMPLETE_WITH_SUFFICIENT_EVIDENCE"
    else:
        q.state=ContourState.PARTIAL if (q.collected_unique_count or q.parsed_count or q.failed_count) else ContourState.UNKNOWN
        q.history_eligible=False
        if q.stop_reason in {StopReason.STABLE_NO_GROWTH,StopReason.MAX_ITERATIONS}: q.history_reason="STOP_HEURISTIC_NOT_COMPLETENESS_EVIDENCE"
        elif q.structural_ambiguity: q.history_reason="STRUCTURAL_AMBIGUITY"
        else: q.history_reason="COMPLETENESS_NOT_PROVEN"
    return q

def false_empty_quality(contour:Contour)->ContourQuality:
    return ContourQuality(contour=contour,requested=True,state=ContourState.UNKNOWN,history_eligible=False,history_reason="FALSE_EMPTY_PROTECTION",expected_count=None,expected_count_state=ObservationState.UNKNOWN,coverage_pct=None,warnings=["Container/cards/explicit empty state not found"])
