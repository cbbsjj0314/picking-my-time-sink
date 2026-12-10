# Trusted Mapping Promotion Execution Contract

Status: Draft / Planning-contract. Independent Review Status: Pending. Human Gate: Pending.

## Authority and scope

Human이 선택한 단일 batch는 기존에 identity를 승인한 CHZZK–Steam category 160개를 `chzzk_category_game_mapping`에 한 번 insert하는 범위다. 이 초안의 baseline은 PMTS `main` `87c877b59e49d9ed6290108b92576f12deba42c8`이다. 적용 기준은 [Agent Workflow Runbook](../runbook/agent-workflow.md), [Category-To-Game Mapping Contract](category-to-game-mapping-contract.md), [Combined source view contract](combined-source-view-readiness-contract.md), [Data Governance](../data-governance.md)다. 기존 `CATEGORY-MAPPING-CANDIDATE-REAL-DATA-PROPOSAL-SMOKE-001`의 Human Gate는 [read-only smoke 1회](https://github.com/cbbsjj0314/picking-my-time-sink/pull/196#issuecomment-6025903323)에 한정된다. `Combined`의 기존 application 승인도 해당 view의 적용에 한정된다. 이 batch에 적용되는 기승인 실행 ticket은 확인되지 않았다.

2026-10-14 Human 결정은 Cloud → WSL2 cutover 및 새 host 정상 동작 검증 전 신규 mapping 관련 production mutation을 금지했다. [Runtime authority contract](cloud-runtime-authority-and-off-host-recovery-boundary.md#temporary-operational-authority-exception)와 [operator evidence](https://github.com/cbbsjj0314/picking-my-time-sink/pull/198#issuecomment-6405189159)는 cutover 완료를 뒷받침한다. Human은 제한 해석과 현재 writer authority를 명시하고, 제한이 적용되면 이 exact batch에만 예외를 승인해야 한다. 별도 explicit execution handoff와 아래 gate가 충족되기 전에는 production 접속이나 SQL 실행을 시작하지 않는다. Schema, runtime, API, Web, scheduler, tracked universe와 `Combined` formula 변경은 범위 밖이다.

## Batch and provenance

- 유일한 write 입력은 기존 offline 검증을 통과한 private 승인 manifest의 원본 바이트다. 기존 private 검증 기록에 고정된 SHA-256 digest를 사용한다. Human Gate와 Fresh-context reviewer는 동일한 private batch reference로 manifest와 전체 digest를 확인한다. 실행 직전 실제 로드할 byte stream의 digest가 기록과 일치하는지, 고유 `chzzk_category_id` 160개와 고유 `canonical_game_id` 157개 및 필수 값과 provenance가 있는지 검증한다. Trim, case folding, 대상 교체, subset 실행을 허용하지 않는다.
- 각 행의 `chzzk_category_id`, `canonical_game_id` 및 승인된 Steam AppID를 원래 Human 승인 결정, 해당 원본 결정을 특정할 수 있는 참조, 해당되는 교차 검증 근거에 연결해 private evidence에 보존한다. 기존 승인과 offline 검증 결과를 재사용하며 승인 목록 재생성이나 새 identity 판정은 범위 밖이다. 승인된 Steam AppID는 `game_external_id` 검증에 사용한다.
- 기존 offline 대조는 검증 당시 snapshot에서 통과했다. 실행 시에는 잠금 아래에서 확인한 현재 상태로 예상 합집합을 계산한다.

## Execution and verification

1. **Current-state preflight.** 별도 승인 후 operator가 authoritative writer, database, schema-qualified objects와 전체 행을 확인할 수 있는 기존 role을 확인한다. Live DDL의 PK/FK/check, trigger/rule, RLS 및 write 경로가 exact insert와 검증을 보장하는지 확인한다. 승인된 실행 window에서 아래 작업을 한 transaction으로 수행한다. 첫 상태 조회 전에 `chzzk_category_game_mapping`에는 `SHARE ROW EXCLUSIVE`, `dim_game`, `game_external_id`, `tracked_game`에는 `SHARE` table lock을 고정 순서로 얻는다. 같은 순서로 복구한다. `NOWAIT` 또는 짧은 `lock_timeout`과 유한한 statement/transaction 대기 한도를 사용한다. 잠금이나 가시성이 부족하면 중단한다. Recurring job이나 DB 권한을 변경하지 않는다. [PostgreSQL LOCK](https://www.postgresql.org/docs/current/sql-lock.html)
2. **Eligibility and baseline.** 기존 mapping의 전체 행을 private before-image로 확보한다. Batch key가 한 개라도 이미 있으면 동일 target이어도 중단한다. 모든 승인 target이 `dim_game`에 존재하고 승인 `steam_appid`가 `game_external_id`의 `source = 'steam'`에서 동일 canonical target에 유일하게 연결되며, `tracked_game` 상태가 승인 범위에 속하는지 확인한다. Batch 내부와 기존 trusted rows에 걸친 many-to-one group, inactive target의 정확한 범위를 private 승인 근거와 대조한다. 누락, AppID mismatch, 미승인 inactive 또는 not-tracked 상태, 승인 범위를 바꾸는 cardinality drift가 있으면 전체 batch를 중단한다. 관련 없는 기존 행의 차이는 실시간 baseline에 반영한다.
3. **Atomic insert and pre-commit.** 같은 transaction에서 `mapping_status = 'trusted'` 및 승인된 provenance로 160개를 plain `INSERT`한다. Upsert, `ON CONFLICT DO NOTHING`, 기존 행 수정, partial commit을 금지한다. `RETURNING`의 전체 persisted row를 사용해 expected batch와 양방향 대조하고, table 전체가 before-image와 batch의 정확한 합집합인지 모든 column 기준으로 확인한다. `srv_chzzk_category_game_mapping`의 exact batch identity 및 category/canonical cardinality를 확인한다. 승인된 active/trusted membership은 `srv_combined_game_activity_7d` grain과 일치해야 한다. 관측 유무나 metric 값의 고정 결과는 요구하지 않는다. Commit 전에 DB identity, manifest digest, transaction 식별 근거, before-image 및 실제 insert 전체 행을 연결한 private receipt를 보존한다. Assertion, lock, constraint, receipt 저장 실패 시 전체를 `ROLLBACK`한다.
4. **Post-commit.** 같은 writer에서 새 read-only consistent snapshot으로 exact batch와 기존 행 보존, expected cardinality 및 serving identity를 즉시 확인하고 commit 결과를 private receipt에 남긴다. 검증 완료 전 다음 mapping 작업을 시작하지 않는다. Commit 응답 단절이나 검증 실패 시 추가 쓰기를 중단한다. 같은 DB에서 receipt와 현재 상태를 대조해 반영, 미반영 또는 미확정 상태를 판별한다. Exact batch가 없고 before-image가 일치해도 새 실행은 승인 범위를 확인하고 preflight부터 시작한다. 부분 일치, 외부 변경 또는 상태 불명확 시 승인된 operator가 조사한다. Blind retry를 금지한다.

## Exact-batch recovery

Commit 전에는 transaction rollback으로 종료한다. Commit 후 삭제는 Human이 명시적으로 승인한 recovery 범위에서만 별도 atomic transaction으로 수행한다. 기존 승인에 해당 batch의 recovery 조건이 명시되어 있으면 그 조건을 적용한다. 승인된 private receipt의 exact keys와 전체 inserted row image가 모두 맞고 batch 소유권과 후속 변경 부재를 확인할 수 있을 때만 해당 160개 행을 삭제한다. `source_kind`, 날짜, 대상 게임 등의 넓은 predicate로 삭제하지 않는다. 잠금 아래 현재 non-batch rows를 확보하고 `DELETE RETURNING`이 receipt의 exact batch와 일치하며 나머지 행 전체가 그대로인지 commit 전에 검증한다. 새 read-only snapshot에서 batch 부재와 나머지 mapping 보존을 확인한다. 변경, 누락, 재삽입 의심 또는 복구 영향이 있으면 삭제하지 않고 Human에게 반환한다. Full DB restore는 이 계약 범위 밖이다.

## Review, Human Gate, and evidence

- **Risk Level `High`. Review Level `Fresh-context`. Human Gate Required `Yes`.** Trusted production data와 `Combined` input을 바꾸므로 별도 read-only Fresh-context review에서 manifest binding, private one-off 실행 입력과 절차, lock과 transaction, conflict/rollback 검증, privacy, 기존 `Combined` 영향을 확인한다. 같은 Draft PR에 runbook이 요구하는 human-authored independent review evidence를 남기고 blocking findings를 해결해 `Passed`를 확인한다. `.github/PULL_REQUEST_TEMPLATE.md`에 static validation과 applicable CI를 기록한다. 이 batch에는 pre-gate merge 허용 근거가 없다.
- **Human decisions `Pending`.** 하나의 범위 지정 Human Gate에서 2026-10-14 제한의 적용 여부 또는 exact batch 예외, inactive target 포함, 승인 범위의 many-to-one 및 기존 `Combined` 효과, `source_kind = 'human_identity_review'`를 확정한다. Inactive target은 identity view에 들어가며 inactive 상태에서는 active `Combined` activity universe에서 제외된다. `srv_combined_game_overview`의 deterministic single-row 선택은 달라질 수 있다. `srv_combined_game_activity_7d`는 이미 저장된 window 관측을 canonical game과 bucket별로 합치므로 활동 지표가 즉시 달라질 수 있다. 이 batch는 metric formula와 `bounded_sample` 의미를 유지한다.
- `source_kind`는 checked-in DDL상 nonempty `TEXT`다. `human_identity_review`는 batch에 대한 제안값이며 기존 `manual_hint` rows를 보존한다. `reviewed_by`와 `reviewed_at`은 확인된 batch attestation 주체와 시각을 쓰도록 제안한다. 원래 row별 승인 근거는 private provenance에 보존한다. `created_at`과 `updated_at`에는 기존 insert 기본값을 사용한다. Human은 attestation 의미와 exact 실행 및 복구 권한을 명시하고 직접 GitHub PR comment 또는 review를 게시한다. PR merge나 기존 identity approval은 실행 승인으로 사용하지 않는다.
- Public contract와 단일 Draft PR에는 batch reference, sanitized aggregate, 승인 범위, 검증 결과와 최종 상태만 남긴다. Exact digest, row provenance, before/after images, SQL 입력, receipt, runtime 위치와 자격 증명은 private boundary를 따른다. 자격 증명은 receipt에 기록하지 않는다.

## Procedure consolidation

기존 offline 검증과 Human identity review를 참조해 재분류, manifest 재생성, historical reconciliation 재실행을 생략한다. 별도 production export와 offline 재조립을 in-transaction preflight 및 검증으로 통합한다. 실행 조건과 회복 절차는 이 계약 하나에 둔다. 기존 PR template의 validation과 해당 Fresh-context review, Human Gate evidence를 한 Draft PR에서 관리한다. 신규 permanent runner, harness 변경 또는 별도 review 단계를 추가하지 않는다.
