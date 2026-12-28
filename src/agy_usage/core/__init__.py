"""agy-usage 无宿主依赖核心引擎包（纯 Python 3.12 标准库，零外部依赖）。"""

from .cold_read import (
    BackfillWorkerPool,
    ColdReadGate,
    get_process_memory_bytes,
    iter_lines_chunked,
)
from .commands import (
    detect_dialect,
    extract_program,
    extract_programs,
    normalize_program,
    truncate_command,
)
from .conversation_client import (
    ConversationClient,
    ConversationMeta,
    parse_conversation_meta,
)
from .engine import SessionStoreProtocol, UsageEngine
from .fleet import build_fleet_snapshot, resolve_family_root
from .ledger import (
    StepLedgerResult,
    add_token_parts,
    anchor_prompt_parts,
    balance_token_totals,
    compute_step_ledger,
    estimate_json_tokens,
    estimate_text_tokens,
    fnv1a_32,
    normalize_token_parts,
    record_tally,
    split_output_tokens,
    stable_revision,
    trim_activity_days,
)
from .parser import (
    apply_hook_events,
    decode_tool_args,
    parse_session_incremental,
)
from .side_questions import (
    is_side_question_candidate,
    match_side_question_parent,
    peek_transcript_first_step,
    probe_parent_step_anchor,
)

__all__ = [
    "BackfillWorkerPool",
    "ColdReadGate",
    "ConversationClient",
    "ConversationMeta",
    "SessionStoreProtocol",
    "StepLedgerResult",
    "UsageEngine",
    "add_token_parts",
    "anchor_prompt_parts",
    "apply_hook_events",
    "balance_token_totals",
    "build_fleet_snapshot",
    "compute_step_ledger",
    "decode_tool_args",
    "detect_dialect",
    "estimate_json_tokens",
    "estimate_text_tokens",
    "extract_program",
    "extract_programs",
    "fnv1a_32",
    "get_process_memory_bytes",
    "is_side_question_candidate",
    "iter_lines_chunked",
    "match_side_question_parent",
    "normalize_program",
    "normalize_token_parts",
    "parse_conversation_meta",
    "parse_session_incremental",
    "peek_transcript_first_step",
    "probe_parent_step_anchor",
    "record_tally",
    "resolve_family_root",
    "split_output_tokens",
    "stable_revision",
    "trim_activity_days",
    "truncate_command",
]
