# BotForge design decisions (excerpt)

This file keeps the design decisions that the regression tests check against. Sections are append-only:
a later section replaces a rule of an earlier one by naming it, and the earlier text is left as it was.

## R13 主 CEO bot 與照單自動派出

| R13 | 團隊任務改成自動照單派出，並設一個主 CEO 決定派給誰。①新 bot `chief`（主CEO，只排單與整合）；`teams.json` 頂層加 `"chief": "chief"`。②一次自動執行＝一個 run，狀態在 `runs/<run_id>/run.json`；`kind=team`：PM 排單(plan)→解析驗證分工單→依相依順序派隊員(item)→PM 整合(integrate)→done；`kind=chief`：chief 排單→每個 assignment 展開成子團隊 run（`team:`）或直接派 bot（`bot:`）→chief 整合→done。③推進器 `teamrun.py`＋`scripts/teamrun_tick.py`，排程腳本 `scripts/register_BotForgeTeamRuns.ps1` 每分鐘一次、經 HiddenRun 背景啟動；腳本只負責註冊，由維運者驗收後手動執行。④**單工閘**：派工服務同時只跑一張互動工單，推進器派單前掃進度檔，有 `status=進行中` 或 `qc_status=FAIL 重做中` 就這輪不派（實作多加一條：進度檔超過 12 小時沒動視為死掉的殘檔，不擋）。⑤**花費上限**：每個 run（含子 run）各自派出上限 20 張，到了 `paused`；每輪整體最多派 1 張新任務；每個 run 每輪最多推進一步。⑥**失敗**不自動重試：步驟終態「失敗」或「兩驗不過」→ 該 run 與上層 run `paused`；`FAIL 重做中` 不算失敗。重派靠 Operator `run-control retry`（只對失敗步驟、每步最多 1 次），`resume` 只解除暫停、不重派。⑦分工單格式錯→自動對 PM 再派一次修正單，仍錯→暫停。⑧所有派單走 `forge.cmd_assign`，稽核 `source: run`、`run_id`、`step_id`。⑨動詞 `run-start`（必須 `confirm=RUN`）、`runs`、`run`、`run-control`（pause／resume／skip／retry／add）。 |

## R13 修正（只追加，上方 R13 原文不改）

| R13 修正 | ①**花費上限＝整棵 run 樹合計 15 張**（`MAX_TASKS = 15`），達上限整棵樹 `paused`、原因「達上限」。取代 R13 第 ⑤ 點的「每個 run 各自 20 張」。②**暫停往下傳**：對任一 run `pause`，其所有子孫 run 一併 `paused`，原因記「上層暫停」（`pause_kind=ancestor`）；`resume` 只解除原因為「上層暫停」的子孫。③**壞資料夾隔離**：`load_all` 逐一載入，單一 run 損壞只讓該 run 以記憶體替身顯示為 `error`，其餘照常推進。④`run-start` 的 request 上限 8000 字。⑤**單工閘判準（取代 R13 第 ④ 點括號內「進度檔超過 12 小時沒動視為死掉的殘檔，不擋」，該句作廢）**：進度檔年齡完全不看。`qc_status` 為「FAIL 重做中」或「驗收中」、或 `status` 為「驗收中」一律阻擋；`status` 為「進行中」時，只有 `finished_at` 非空且 `pid` 不存在或為空才視為非進行中，其餘阻擋；其他終態只要 `pid` 仍有值也阻擋。⑥團隊 run 的 `add` 允許隊外 bot，步驟與稽核記 `cross_team: true`。⑦分工單取結果檔**最後一個完整** ```json 區塊，圍欄只認行首。⑧`run` 回覆的每個 team 步驟帶 `child_run_id`，`run-control` 對子 run_id 直接生效。 |

## R13 修正 2（只追加，上方 R13 與 R13 修正原文不改）

| R13 修正 2 | ①**單工閘判序（取代 R13 修正第 ⑤ 點）**，依序命中即定、進度檔年齡與殘留 pid 不看：a) `qc_status` 為「驗收中」或「FAIL 重做中」→ 擋；b) `status` 為「驗收中」或「進行中」→ 擋，其中 `finished_at` 空且 `pid` 已不在系統者視為孤兒，仍擋但警告註明孤兒；c) 其餘終態（完成、失敗、停止、兩驗不過、PASS）→ 不擋，pid 無關。②**壞夾錯誤落檔**：run 夾是連結或重解析點、run.json 壞掉時，除了清單標 `error`，另把 `{run_id, path, reason, time}` 只追加寫進 `runs/_errors.json`（同一夾同一原因只記一次）並在 `runs/_tick.log` 加一行；兩檔都在 runs 根，絕不寫進連結門後。③**擋單警告**：推進器被同一張 job 連續擋超過 2 小時（狀態存 `runs/_gate_state.json`）→ 在 `runs/_tick.log` 寫一行「擋單警告」並記稽核 `run-gate-warn`，每小時最多一行；被擋的 job 換了就重算，閘放行即清除狀態。 |

- R13 修正 2 補記：gate_check 的「進行中」一律擋，不再因 finished_at 有值且 pid 空而放行；孤兒判定不變（進行中、finished_at 空、pid 已死）仍走 2 小時警告。
