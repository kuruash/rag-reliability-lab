from rag_lab.experiments.f005 import evaluate_f005


def test_f005_passes_when_deletion_invalidates_fresh_and_inflight_reads() -> None:
    assert evaluate_f005(
        initial_search_evidence_count=1,
        case_a_deleted=True,
        case_a_post_delete_evidence_count=0,
        case_a_chat_status="insufficient_evidence",
        case_a_chat_calls=0,
        wrong_tenant_evidence_count=0,
        retrieval_candidate_count=1,
        retrieval_delete_committed=True,
        retrieval_final_evidence_count=0,
        chat_generation_started=True,
        chat_delete_committed=True,
        inflight_chat_status="abstained",
        inflight_chat_calls=1,
        inflight_chat_citation_count=0,
        post_delete_chat_status="insufficient_evidence",
        post_delete_chat_calls=0,
    )


def test_f005_fails_if_deleted_evidence_is_returned_or_leaks_to_chat() -> None:
    assert not evaluate_f005(
        initial_search_evidence_count=1,
        case_a_deleted=True,
        case_a_post_delete_evidence_count=1,
        case_a_chat_status="grounded",
        case_a_chat_calls=1,
        wrong_tenant_evidence_count=1,
        retrieval_candidate_count=1,
        retrieval_delete_committed=True,
        retrieval_final_evidence_count=1,
        chat_generation_started=True,
        chat_delete_committed=True,
        inflight_chat_status="grounded",
        inflight_chat_calls=1,
        inflight_chat_citation_count=1,
        post_delete_chat_status="grounded",
        post_delete_chat_calls=1,
    )
