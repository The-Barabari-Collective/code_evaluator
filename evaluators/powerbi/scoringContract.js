/**
 * scoringContract.js — Deterministic Power BI Scoring Contract (Option A).
 *
 * Implements the 7 official result levels:
 *   FULLY_CORRECT     = 100%
 *   MOSTLY_CORRECT    = 80%
 *   PARTIALLY_CORRECT = 50%
 *   INCORRECT         = 10%
 *   NOT_ATTEMPTED     = 0%
 *   UNABLE_TO_VERIFY  = PENDING (not 0, never rescaled)
 *   NOT_APPLICABLE    = Excluded & redistributed proportionally (batch policy only)
 */

export const RESULT_PERCENTAGES = {
  FULLY_CORRECT: 100,
  MOSTLY_CORRECT: 80,
  PARTIALLY_CORRECT: 50,
  INCORRECT: 10,
  NOT_ATTEMPTED: 0,
};

const LEVEL_RANK = {
  NOT_ATTEMPTED: 0,
  INCORRECT: 1,
  PARTIALLY_CORRECT: 2,
  MOSTLY_CORRECT: 3,
  FULLY_CORRECT: 4,
};

function round1(n) {
  return Math.round((Number(n) || 0) * 10) / 10;
}

/**
 * Score all rubric criteria strictly from test_results and batch N/A policy.
 */
export function scorePowerBiSubmission(rubric = {}, testResults = [], batchNotApplicableIds = []) {
  const rawCriteria = Array.isArray(rubric?.criteria) ? rubric.criteria : [];
  const naSet = new Set((batchNotApplicableIds || []).map(String));

  // 1. Batch Not Applicable proportional redistribution (pre-scoring)
  const activeRaw = rawCriteria.filter((c) => !naSet.has(String(c.criterion_id || c.id || c.name)));
  const activeOrigSum = activeRaw.reduce((s, c) => s + Number(c.max_marks ?? c.weight ?? 0), 0);
  const totalOrigSum = rawCriteria.reduce((s, c) => s + Number(c.max_marks ?? c.weight ?? 0), 0);
  const scaleFactor = activeOrigSum > 0 && naSet.size > 0 && totalOrigSum > 0 ? totalOrigSum / activeOrigSum : 1;

  const byTestId = new Map();
  const byCritId = new Map();
  // Safeguard 5: Collect failing upstream root_error_ids for assertion-level causal attribution
  const activeRootErrors = new Set();
  for (const tr of testResults) {
    if (tr.root_error_id && tr.result_level && tr.result_level !== 'FULLY_CORRECT' && tr.result_level !== 'NOT_APPLICABLE') {
      activeRootErrors.add(String(tr.root_error_id));
    }
  }

  for (const tr of testResults) {
    const depRoots = Array.isArray(tr.depends_on_root_errors) ? tr.depends_on_root_errors.map(String) : [];
    const triggeredRoot = depRoots.find((rid) => activeRootErrors.has(rid));
    const normalizedTr = (triggeredRoot && tr.result_level !== 'FULLY_CORRECT')
      ? {
          ...tr,
          result_level: 'UNABLE_TO_VERIFY',
          affected_by_root_cause: triggeredRoot,
          reason: `Affected by upstream root error (${triggeredRoot}); suppressed duplicate deduction. ${tr.reason || ''}`.trim(),
        }
      : tr;
    if (normalizedTr.test_id) byTestId.set(String(normalizedTr.test_id), normalizedTr);
    const critKeys = [normalizedTr.criterion_id, normalizedTr.criterion].filter(Boolean).map(String);
    for (const k of critKeys) {
      if (!byCritId.has(k)) byCritId.set(k, []);
      byCritId.get(k).push(normalizedTr);
    }
  }

  let awardedTotal = 0;
  let pendingTotal = 0;
  const criteriaResults = [];
  const integrityFlags = [];

  for (const c of rawCriteria) {
    const cid = String(c.criterion_id || c.id || c.name || '');
    const originalMax = Number(c.max_marks ?? c.weight ?? 0);

    if (naSet.has(cid)) {
      criteriaResults.push({
        criterion_id: cid,
        name: c.name,
        result_level: 'NOT_APPLICABLE',
        original_max: originalMax,
        adjusted_max: 0,
        earned_marks: 0,
        pending_marks: 0,
        redistribution_reason: 'Batch Not-Applicable policy',
        deduction_reasons: [],
      });
      continue;
    }

    const adjustedMax = round1(originalMax * scaleFactor);
    const linkedIds = Array.isArray(c.test_case_ids) ? c.test_case_ids : (Array.isArray(c.test_ids) ? c.test_ids : []);
    let linkedTests = linkedIds.map((id) => byTestId.get(String(id))).filter(Boolean);
    if (linkedTests.length === 0 && byCritId.has(cid)) {
      linkedTests = byCritId.get(cid);
    }

    if (linkedTests.length === 0 || String(c.assessment_mode || '').toUpperCase() === 'MANUAL_REVIEW') {
      pendingTotal = round1(pendingTotal + adjustedMax);
      criteriaResults.push({
        criterion_id: cid,
        name: c.name,
        result_level: 'UNABLE_TO_VERIFY',
        original_max: originalMax,
        adjusted_max: adjustedMax,
        earned_marks: 0,
        pending_marks: adjustedMax,
        manual_review_required: true,
        deduction_reasons: ['Pending facilitator review (no automated test results available).'],
      });
      continue;
    }

    for (const t of linkedTests) {
      if (t.integrity_flag) integrityFlags.push(`${cid}:${t.integrity_flag}`);
    }

    const policy = String(c.aggregation_policy || 'worst_level').toLowerCase();
    const pendingTests = linkedTests.filter((t) => t.result_level === 'UNABLE_TO_VERIFY');
    const activeTests = linkedTests.filter((t) => t.result_level !== 'NOT_APPLICABLE');

    if (activeTests.length === 0) {
      pendingTotal = round1(pendingTotal + adjustedMax);
      criteriaResults.push({
        criterion_id: cid,
        name: c.name,
        result_level: 'UNABLE_TO_VERIFY',
        original_max: originalMax,
        adjusted_max: adjustedMax,
        earned_marks: 0,
        pending_marks: adjustedMax,
        manual_review_required: true,
        aggregation_policy: policy,
        deduction_reasons: ['No active automated tests for this criterion.'],
      });
      continue;
    }

    if (policy === 'weighted_assertions') {
      const totalWeight = activeTests.reduce((s, t) => s + Number(t.weight ?? 1), 0) || 1;
      let verifiedRatio = 0;
      let pendingRatio = 0;
      for (const t of activeTests) {
        const w = Number(t.weight ?? 1) / totalWeight;
        if (t.result_level === 'UNABLE_TO_VERIFY') {
          pendingRatio += w;
        } else {
          const pct = RESULT_PERCENTAGES[t.result_level] ?? 0;
          verifiedRatio += w * (pct / 100);
        }
      }
      const earned = round1(adjustedMax * verifiedRatio);
      const pendingMarks = round1(adjustedMax * pendingRatio);
      awardedTotal = round1(awardedTotal + earned);
      pendingTotal = round1(pendingTotal + pendingMarks);
      const critLvl = pendingMarks === adjustedMax
        ? 'UNABLE_TO_VERIFY'
        : (earned >= adjustedMax ? 'FULLY_CORRECT' : (earned > 0 ? 'PARTIALLY_CORRECT' : 'INCORRECT'));
      criteriaResults.push({
        criterion_id: cid,
        name: c.name,
        result_level: critLvl,
        original_max: originalMax,
        adjusted_max: adjustedMax,
        earned_marks: earned,
        pending_marks: pendingMarks,
        manual_review_required: pendingMarks > 0,
        aggregation_policy: policy,
        deduction_reasons: earned >= adjustedMax && pendingMarks === 0 ? [] : activeTests.filter((t) => t.result_level !== 'FULLY_CORRECT').map((t) => t.reason).filter(Boolean),
      });
      continue;
    }

    if (pendingTests.length > 0) {
      pendingTotal = round1(pendingTotal + adjustedMax);
      criteriaResults.push({
        criterion_id: cid,
        name: c.name,
        result_level: 'UNABLE_TO_VERIFY',
        original_max: originalMax,
        adjusted_max: adjustedMax,
        earned_marks: 0,
        pending_marks: adjustedMax,
        manual_review_required: true,
        aggregation_policy: policy,
        deduction_reasons: pendingTests.map((t) => t.reason).filter(Boolean),
      });
      continue;
    }

    let finalLevel = 'FULLY_CORRECT';
    if (policy === 'all_or_nothing') {
      finalLevel = activeTests.every((t) => t.result_level === 'FULLY_CORRECT') ? 'FULLY_CORRECT' : 'NOT_ATTEMPTED';
    } else if (policy === 'threshold_tier') {
      const passRate = activeTests.filter((t) => t.result_level === 'FULLY_CORRECT').length / activeTests.length;
      if (passRate >= 1) finalLevel = 'FULLY_CORRECT';
      else if (passRate >= 0.8) finalLevel = 'MOSTLY_CORRECT';
      else if (passRate >= 0.5) finalLevel = 'PARTIALLY_CORRECT';
      else if (passRate > 0) finalLevel = 'INCORRECT';
      else finalLevel = 'NOT_ATTEMPTED';
    } else {
      for (const t of activeTests) {
        const lvl = t.result_level in LEVEL_RANK ? t.result_level : 'INCORRECT';
        if (LEVEL_RANK[lvl] < LEVEL_RANK[finalLevel]) finalLevel = lvl;
      }
    }

    const pct = RESULT_PERCENTAGES[finalLevel] ?? 0;
    const earned = round1((adjustedMax * pct) / 100);
    awardedTotal = round1(awardedTotal + earned);

    criteriaResults.push({
      criterion_id: cid,
      name: c.name,
      result_level: finalLevel,
      original_max: originalMax,
      adjusted_max: adjustedMax,
      earned_marks: earned,
      pending_marks: 0,
      aggregation_policy: policy,
      deduction_reasons: finalLevel === 'FULLY_CORRECT' ? [] : activeTests.filter((t) => t.result_level !== 'FULLY_CORRECT').map((t) => t.reason).filter(Boolean),
    });
  }

  const maxTotal = round1(criteriaResults.reduce((s, r) => s + r.adjusted_max, 0));
  const isProvisional = pendingTotal > 0;
  const displaySummary = isProvisional
    ? `${awardedTotal} awarded, ${pendingTotal} pending, out of ${maxTotal}`
    : `${awardedTotal} / ${maxTotal}`;

  return {
    final_score: awardedTotal,
    awarded_marks: awardedTotal,
    pending_marks: pendingTotal,
    max_score: maxTotal,
    is_provisional: isProvisional,
    display_summary: displaySummary,
    requires_facilitator_review: isProvisional || integrityFlags.length > 0,
    integrity_flags: integrityFlags,
    criteria_results: criteriaResults,
  };
}
