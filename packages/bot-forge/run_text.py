"""Run cancellation interface copy, centralized for APP2 localization."""
TEXT = dict(cancelled="已取消", cancel="取消任務", terminal="這個任務已結束，不能再操作",
    ignored="取消後不收結果；已送出的工單繼續執行，不強制停止",
    child_cancelled="子任務已取消", cli_help="取消任務與子任務，已送出的工單不強制停止",
    reason_help="取消理由", incomplete_tree="子任務索引不完整",
    actions="action 只准 pause、resume、skip、retry、add、approve、cancel",
    chief_done="已取消任務；已送出的工單繼續執行，結果不再採用",
    chief_reason="Operator對話要求取消",
    chief_prompt='明確取消任務用 cancel 動作：run_id、reason（理由）。取消後不再派單，已送出的工單不強制停止。')
