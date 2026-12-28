import assert from 'assert';
import fsp from 'fs/promises';
import os from 'os';
import path from 'path';
import { execFile } from 'child_process';
import util from 'util';
import { scorePowerBiSubmission } from '../scoringContract.js';
import { evaluatePowerBiSubmission } from '../evaluatorService.js';
import { generatePowerBiFeedback } from '../aiFeedback.js';
import { validatePowerBiPayload } from '../../../controller/evaluatorController.js';

const execFileP = util.promisify(execFile);

async function createSyntheticPbix(destPath) {
  // Build a valid ZIP archive with Report/Layout (UTF-16LE JSON) and DataMashup stub
  const layout = {
    sections: [
      {
        displayName: 'Executive Overview',
        width: 1280,
        height: 720,
        visibility: 0,
        visualContainers: [
          {
            id: 1,
            x: 20,
            y: 20,
            width: 240,
            height: 120,
            config: JSON.stringify({
              name: 'kpi_rev',
              singleVisual: {
                visualType: 'card',
                projections: { Values: [{ queryRef: 'Sales.Total_Revenue' }] },
                vcObjects: { title: [{ properties: { text: { expr: { Literal: { Value: "'Total Revenue'" } } } } }] },
              },
            }),
          },
          {
            id: 2,
            x: 20,
            y: 160,
            width: 240,
            height: 80,
            config: JSON.stringify({
              name: 'reg_slicer',
              singleVisual: {
                visualType: 'slicer',
                projections: { Values: [{ queryRef: 'DimRegion.Region_Name' }] },
                objects: {
                  data: [{ properties: { mode: { expr: { Literal: { Value: "'Dropdown'" } } } } }],
                  selection: [{ properties: { singleSelect: { expr: { Literal: { Value: 'true' } } } } }],
                },
              },
            }),
          },
        ],
      },
    ],
  };

  const pyCode = `
import io, json, sys, zipfile
layout_bytes = json.dumps(${JSON.stringify(layout)}).encode('utf-16-le')
inner_buf = io.BytesIO()
with zipfile.ZipFile(inner_buf, 'w') as iz:
    iz.writestr('Formulas/Section1.m', b'section Section1; shared Sales = Table.Distinct(Source);')
with zipfile.ZipFile(sys.argv[1], 'w') as zf:
    zf.writestr('Report/Layout', layout_bytes)
    zf.writestr('DataMashup', b'\\x00\\x00\\x00\\x00' + inner_buf.getvalue())
`;
  await execFileP('python', ['-c', pyCode, destPath]);
}

async function runTests() {
  console.log('--- Power BI Evaluator Unit & Integration Tests ---');

  // 1. Scoring Contract: Pending math never rescales
  const scoring = scorePowerBiSubmission(
    {
      criteria: [
        { criterion_id: 'C_MODEL', name: 'Data Modelling', weight: 20, test_case_ids: ['TC_1'] },
        { criterion_id: 'C_DAX', name: 'DAX', weight: 30, test_case_ids: ['TC_2'] },
        { criterion_id: 'C_REP', name: 'Report', weight: 25, test_case_ids: ['TC_3'] },
        { criterion_id: 'C_SEC', name: 'Security', weight: 25, test_case_ids: ['TC_4'] },
      ],
    },
    [
      { test_id: 'TC_1', criterion_id: 'C_MODEL', result_level: 'FULLY_CORRECT', reason: 'ok' },
      { test_id: 'TC_2', criterion_id: 'C_DAX', result_level: 'PARTIALLY_CORRECT', reason: 'half' },
      { test_id: 'TC_3', criterion_id: 'C_REP', result_level: 'MOSTLY_CORRECT', reason: 'minor' },
      { test_id: 'TC_4', criterion_id: 'C_SEC', result_level: 'UNABLE_TO_VERIFY', reason: 'needs viewer test' },
    ]
  );
  // 20 + 15 + 20 = 55 awarded, 25 pending, out of 100
  assert.strictEqual(scoring.awarded_marks, 55);
  assert.strictEqual(scoring.pending_marks, 25);
  assert.strictEqual(scoring.is_provisional, true);
  assert.strictEqual(scoring.display_summary, '55 awarded, 25 pending, out of 100');
  console.log('✅ Scoring contract pending math (55 awarded, 25 pending, out of 100)');

  // 2. Batch Not Applicable proportional redistribution
  const naScoring = scorePowerBiSubmission(
    {
      criteria: [
        { criterion_id: 'C1', name: 'A', weight: 60, test_case_ids: ['T1'] },
        { criterion_id: 'C2', name: 'Service', weight: 40, test_case_ids: ['T2'] },
      ],
    },
    [{ test_id: 'T1', criterion_id: 'C1', result_level: 'FULLY_CORRECT', reason: 'ok' }],
    ['C2']
  );
  assert.strictEqual(naScoring.awarded_marks, 100);
  assert.strictEqual(naScoring.pending_marks, 0);
  console.log('✅ Batch Not-Applicable redistribution works');

  // 3. Payload validation
  assert.throws(() => validatePowerBiPayload({ type: 'powerbi' }), /required/i);
  validatePowerBiPayload({ type: 'powerbi', fileUrl: 'https://drive.google.com/file/d/abc123/view' });
  console.log('✅ Payload validation works');

  // 4. End-to-end synthetic .pbix + corrupted .pbix + wrong format
  const tmpDir = await fsp.mkdtemp(path.join(os.tmpdir(), 'pbi-test-'));
  try {
    const pbitRes = await evaluatePowerBiSubmission({ filePath: path.join(tmpDir, 'bad.pbit') }, 't_pbit');
    assert.strictEqual(pbitRes.evaluation_status, 'WRONG_FORMAT');
    assert.strictEqual(pbitRes.marks, null);
    console.log('✅ Wrong format (.pbit) returns WRONG_FORMAT with marks=null');

    const corruptPath = path.join(tmpDir, 'corrupt.pbix');
    await fsp.writeFile(corruptPath, 'not a zip');
    const corruptRes = await evaluatePowerBiSubmission({ filePath: corruptPath }, 't_corrupt');
    assert.strictEqual(corruptRes.evaluation_status, 'INVALID_FILE');
    assert.strictEqual(corruptRes.marks, null);
    console.log('✅ Corrupted .pbix returns INVALID_FILE with marks=null');

    const pbixPath = path.join(tmpDir, 'student.pbix');
    await createSyntheticPbix(pbixPath);
    process.env.POWERBI_SKIP_AI = 'true';
    const okRes = await evaluatePowerBiSubmission(
      {
        filePath: pbixPath,
        bypassCache: true,
        assignmentName: 'A07 Report Test',
        rubric: {
          criteria: [
            { criterion_id: 'CRIT_KPI', name: 'KPI Card', weight: 40, test_case_ids: ['TC_KPI'] },
            { criterion_id: 'CRIT_PQ', name: 'Power Query', weight: 30, test_case_ids: ['TC_PQ'] },
            { criterion_id: 'CRIT_DAX', name: 'DAX Calc', weight: 30, test_case_ids: ['TC_DAX'] },
          ],
        },
        manifest: {
          testCases: [
            { test_id: 'TC_KPI', criterion_id: 'CRIT_KPI', test_type: 'REPORT_VISUAL', visualType: 'card', requiredField: 'Total_Revenue', requiredPageName: 'Executive Overview' },
            { test_id: 'TC_PQ', criterion_id: 'CRIT_PQ', test_type: 'POWER_QUERY_M', requiredMTokens: ['Table.Distinct'] },
            { test_id: 'TC_DAX', criterion_id: 'CRIT_DAX', test_type: 'DAX_EXECUTION', daxQuery: 'EVALUATE ROW("v", [Total_Revenue])', expectedValue: 100 },
          ],
        },
      },
      't_e2e'
    );
    assert.strictEqual(okRes.evaluation_status, 'EVALUATED');
    assert.strictEqual(okRes.awarded_marks, 70);
    assert.strictEqual(okRes.pending_marks, 30);
    assert.strictEqual(okRes.is_provisional, true);
    assert.strictEqual(okRes.display_summary, '70 awarded, 30 pending, out of 100');
    console.log('✅ End-to-end synthetic .pbix graded:', okRes.display_summary);
  } finally {
    await fsp.rm(tmpDir, { recursive: true, force: true }).catch(() => {});
  }

  // 7. Criterion aggregation policies: weighted_assertions & threshold_tier (17/18 pass)
  const tests18 = Array.from({ length: 18 }, (_, idx) => ({
    test_id: `T_${idx + 1}`,
    criterion_id: 'C_REV',
    result_level: idx === 17 ? 'INCORRECT' : 'FULLY_CORRECT',
  }));
  const tierRes = scorePowerBiSubmission(
    { criteria: [{ criterion_id: 'C_REV', name: 'Total Revenue', weight: 15, aggregation_policy: 'threshold_tier' }] },
    tests18
  );
  // 17/18 = 94.4% >= 80% -> MOSTLY_CORRECT (80% of 15 = 12)
  assert.strictEqual(tierRes.awarded_marks, 12);
  assert.strictEqual(tierRes.criteria_results[0].result_level, 'MOSTLY_CORRECT');

  const weightedRes = scorePowerBiSubmission(
    { criteria: [{ criterion_id: 'C_W', name: 'Weighted Revenue', weight: 20, aggregation_policy: 'weighted_assertions' }] },
    [
      { test_id: 'TW1', criterion_id: 'C_W', weight: 4, result_level: 'FULLY_CORRECT' },
      { test_id: 'TW2', criterion_id: 'C_W', weight: 1, result_level: 'UNABLE_TO_VERIFY' },
    ]
  );
  assert.strictEqual(weightedRes.awarded_marks, 16);
  assert.strictEqual(weightedRes.pending_marks, 4);
  assert.strictEqual(weightedRes.display_summary, '16 awarded, 4 pending, out of 20');
  console.log('✅ Criterion aggregation policies (threshold_tier & weighted_assertions) work');

  // 8. Power Query row-level multiset comparison catches value mismatch with identical row/null/dup counts
  const pqPyCheck = await execFileP('python', [
    '-c',
    `import json, sys; sys.path.insert(0, 'evaluators/powerbi/engine'); import powerbi_evaluator as pe; m = pe._compare_table_rows([{'Customer':'Asha','Region':'North'},{'Customer':'Rahul','Region':'North'},{'Customer':'Rohit','Region':'West'}], [{'Customer':'Asha','Region':'North'},{'Customer':'Rahul','Region':'South'},{'Customer':'Rohit','Region':'West'}]); assert m and '1 missing row' in m, m; print('ROW_MULTISET_OK')`
  ]);
  assert(pqPyCheck.stdout.includes('ROW_MULTISET_OK'));
  console.log('✅ Power Query row-level multiset comparison catches value swaps');

  // 9. Assertion-level dependency causal attribution (Safeguard 5)
  const depRes = scorePowerBiSubmission(
    {
      criteria: [
        { criterion_id: 'C_REL', name: 'Star Schema', weight: 20 },
        { criterion_id: 'C_DAX', name: 'Measures', weight: 20, aggregation_policy: 'weighted_assertions' },
      ],
    },
    [
      { test_id: 'TR1', criterion_id: 'C_REL', result_level: 'NOT_ATTEMPTED', root_error_id: 'ERR_MISSING_REL_PROD', reason: 'Missing Product relationship' },
      { test_id: 'TD_DEP', criterion_id: 'C_DAX', weight: 1, result_level: 'INCORRECT', depends_on_root_errors: ['ERR_MISSING_REL_PROD'], reason: 'Product total wrong' },
      { test_id: 'TD_IND', criterion_id: 'C_DAX', weight: 1, result_level: 'FULLY_CORRECT', reason: 'Company grand total right' },
    ]
  );
  assert.strictEqual(depRes.criteria_results[0].earned_marks, 0);
  // Dependent assertion becomes pending (10) instead of double penalty; independent assertion still earns 10!
  assert.strictEqual(depRes.criteria_results[1].earned_marks, 10);
  assert.strictEqual(depRes.criteria_results[1].pending_marks, 10);
  console.log('✅ Assertion-level causal dependency suppression preserves independent marks');

  // 10. Dynamic A10 assignment proof (zero core code changes) + Mocked AI evidence-ID guard
  const a10Tmp = await fsp.mkdtemp(path.join(os.tmpdir(), 'pbi-a10-'));
  try {
    const a10Pbix = path.join(a10Tmp, 'A10_Model.pbix');
    await createSyntheticPbix(a10Pbix);
    const a10Res = await evaluatePowerBiSubmission(
      {
        submissionId: 'sub_a10',
        assignmentId: 'A10_ADV_MODELING',
        assignmentName: 'A10 – Advanced Power BI Data Modelling',
        filePath: a10Pbix,
        bypassCache: true,
        rubric: {
          criteria: [
            { criterion_id: 'A10_PQ', name: 'Power Query', weight: 30, test_case_ids: ['TC_A10_PQ'] },
            { criterion_id: 'A10_VIZ', name: 'Dashboard Visuals', weight: 40, test_case_ids: ['TC_A10_VIZ'] },
            { criterion_id: 'A10_DAX', name: 'DAX Calculations', weight: 30, test_case_ids: ['TC_A10_DAX'] },
          ],
        },
        manifest: {
          version: 'a10-v1',
          testCases: [
            { test_id: 'TC_A10_PQ', criterion_id: 'A10_PQ', test_type: 'POWER_QUERY_M', requiredMTokens: ['Table.Distinct'] },
            { test_id: 'TC_A10_VIZ', criterion_id: 'A10_VIZ', test_type: 'REPORT_VISUAL', visualType: 'card', requiredField: 'Total_Revenue', requiredPageName: 'Executive Overview' },
            { test_id: 'TC_A10_DAX', criterion_id: 'A10_DAX', test_type: 'DAX_EXECUTION', daxQuery: 'EVALUATE ROW("x", [Total_Revenue])', expectedValue: 500 },
          ],
        },
      },
      't_a10'
    );
    assert.strictEqual(a10Res.evaluation_status, 'EVALUATED');
    assert.strictEqual(a10Res.awarded_marks, 70);
    assert.strictEqual(a10Res.pending_marks, 30);

    // Mocked AI citing nonexistent evidence_id -> rejected back to deterministic fallback
    const badAi = await generatePowerBiFeedback(
      { display_summary: '70 / 100', awarded_marks: 70, pending_marks: 0, criteria_results: [{ criterion_id: 'A10_PQ', name: 'PQ', result_level: 'FULLY_CORRECT', earned_marks: 30, adjusted_max: 30, pending_marks: 0 }] },
      { evidence_registry: [{ evidence_id: 'EV_REAL_1' }] },
      'A10',
      { chat: { completions: { create: async () => ({ choices: [{ message: { content: JSON.stringify({ summary: 'Fake score 100', strengths: [], issues: [], criterion_reasons: {}, cited_evidence_ids: ['EV_FABRICATED_999'] }) } }] }) } } }
    );
    assert.strictEqual(badAi.feedback_status, 'FALLBACK_DETERMINISTIC');
    console.log('✅ Dynamic A10 manifest & AI evidence-ID rejection verified');
  } finally {
    await fsp.rm(a10Tmp, { recursive: true, force: true }).catch(() => {});
  }

  // 11. Power Query M token check scopes to target tableName query (no cross-query false pass)
  const pqScopeCheck = await execFileP('python', [
    '-c',
    `import sys; sys.path.insert(0, 'evaluators/powerbi/engine'); import powerbi_evaluator as pe; ev = {'data_evidence': {'tables': [{'table_name': 'Sheet1'}, {'table_name': 'transactions', 'null_counts': {}, 'duplicate_rows': 0}]}, 'power_query_evidence': {'queries': [{'TableName': 'Sheet1', 'Expression': 'Excel.Workbook(...) Table.PromoteHeaders(...)'}, {'TableName': 'transactions', 'Expression': 'Csv.Document(...)'}], 'datamashup_m': []}}; res = pe._eval_power_query_check({'tableName': 'transactions', 'requiredMTokens': ['Csv.Document', 'Table.PromoteHeaders']}, ev); assert res['result_level'] == 'INCORRECT' and 'Table.PromoteHeaders' in res['reason'], res; print('PQ_SCOPE_OK')`
  ]);
  assert(pqScopeCheck.stdout.includes('PQ_SCOPE_OK'));
  console.log('✅ Power Query M check scopes to target tableName query');

  // 12. Schema-based table resolution: POWER_QUERY_M expecting 'Sales' matches 'data' via expectedColumns (zero hardcoding)
  const pqSchemaMatch = await execFileP('python', [
    '-c',
    `import sys; sys.path.insert(0, 'evaluators/powerbi/engine'); import powerbi_evaluator as pe; ev = {'data_evidence': {'tables': [{'table_name': 'data', 'columns': ['Sales Person', 'Country', 'Amount'], 'row_count': 10, 'null_counts': {}, 'duplicate_rows': 0}]}, 'power_query_evidence': {'queries': [{'TableName': 'data', 'Expression': 'Excel.Workbook(...) Table.PromoteHeaders(...)'}], 'datamashup_m': []}}; ok = pe._eval_power_query_check({'tableName': 'Sales', 'expectedColumns': ['Sales Person', 'Country', 'Amount'], 'requiredMTokens': ['Excel.Workbook']}, ev); assert ok['result_level'] == 'FULLY_CORRECT', ok; bad = pe._eval_power_query_check({'tableName': 'Sales', 'expectedColumns': ['OtherCol'], 'requiredMTokens': ['Excel.Workbook']}, ev); assert bad['result_level'] == 'INCORRECT', bad; print('PQ_SCHEMA_OK')`
  ]);
  assert(pqSchemaMatch.stdout.includes('PQ_SCHEMA_OK'));
  console.log('✅ Power Query M schema-based table resolution verified');

  // 13. Scoring contract sets manual_review_required on pending criteria + TABLE_OUTPUT supports DAX calculated tables
  const pendingCheck = scorePowerBiSubmission(
    { criteria: [{ criterion_id: 'c1', name: 'A', weight: 50, test_case_ids: ['t1'] }, { criterion_id: 'c2', name: 'B', weight: 50, test_case_ids: ['t2'] }] },
    [{ test_id: 't1', criterion_id: 'c1', result_level: 'UNABLE_TO_VERIFY', reason: 'Pending 1' }, { test_id: 't2', criterion_id: 'c2', result_level: 'UNABLE_TO_VERIFY', reason: 'Pending 2' }]
  );
  assert(pendingCheck.criteria_results.every((c) => c.manual_review_required === true), 'Pending criteria must carry manual_review_required=true');

  const daxTableCheck = await execFileP('python', [
    '-c',
    `import sys; sys.path.insert(0, 'evaluators/powerbi/engine'); import powerbi_evaluator as pe; ev = {'model_status': 'EXTRACTED', 'data_evidence': {'tables': [{'table_name': 'Calendar', 'columns': ['Date'], 'row_count': 365, 'null_counts': {'Date': 0}, 'duplicate_rows': 0}]}, 'power_query_evidence': {'queries': [], 'datamashup_m': []}}; r = pe._eval_power_query_check({'test_type': 'TABLE_OUTPUT', 'tableName': 'Calendar', 'expectedColumns': ['Date']}, ev); assert r['result_level'] == 'FULLY_CORRECT', r; print('DAX_TBL_OK')`
  ]);
  assert(daxTableCheck.stdout.includes('DAX_TBL_OK'));
  console.log('✅ Pending manual_review_required propagation & DAX TABLE_OUTPUT fallback verified');

  // 14. Same-table RLS, CF numeric boundary (15 vs 0.15), and ftp:// URL rejection
  assert.throws(() => validatePowerBiPayload({ fileUrl: 'ftp://evil.com/a.pbix' }), /Disallowed URL scheme/i);
  const edgePy = await execFileP('python', [
    '-c',
    `import sys; sys.path.insert(0, 'evaluators/powerbi/engine'); import rls_simulator as rls, powerbi_evaluator as pe; r1 = rls.simulate_static_rls([{'RoleName': 'NorthOnly', 'TableName': 'Sales', 'FilterExpression': 'Sales[Region] = "North"'}], {'Sales': [{'Region': 'North', 'Amt': 10}, {'Region': 'South', 'Amt': 20}]}, [], 'Sales', 'Amt'); assert r1['status'] == 'STATIC_SIMULATION_VERIFIED' and r1['allowed_fact_rows'] == 1 and r1['total_sum'] == 10, r1; ev = {'report_evidence': {'status': 'EXTRACTED', 'pages': [{'name': 'P1', 'visuals': [{'visual_type': 'card', 'bound_fields': {'x': 'Amt'}, 'has_conditional_formatting': True, 'conditional_formatting_raw': {'threshold': 0.15}}]}]}}; r2 = pe._eval_report_visual_check({'test_type': 'CONDITIONAL_FORMATTING', 'visualType': 'card', 'requiredField': 'Amt', 'expectedThresholdLiteral': 15}, ev); assert r2['result_level'] == 'PARTIALLY_CORRECT', r2; print('EDGE_OK')`
  ]);
  assert(edgePy.stdout.includes('EDGE_OK'));
  console.log('✅ Same-table RLS, CF numeric boundary (15 vs 0.15), and ftp:// rejection verified');

  // 15. PBIR_FOLDER CF/DrillThrough -> UNABLE_TO_VERIFY, full_tables in RLS/Calendar, worst-rank multi-screenshot
  const p5Check = await execFileP('python', [
    '-c',
    `import sys, tempfile, os; from PIL import Image, ImageDraw; sys.path.insert(0, 'evaluators/powerbi/engine'); import powerbi_evaluator as pe, visual_evidence_evaluator as ve; pbir = pe._eval_report_visual_check({'test_type': 'CONDITIONAL_FORMATTING', 'visualType': 'card'}, {'report_evidence': {'status': 'EXTRACTED', 'report_format': 'PBIR_FOLDER', 'pages': []}}); assert pbir['result_level'] == 'UNABLE_TO_VERIFY', pbir; d = tempfile.mkdtemp(); p1 = os.path.join(d, '1.png'); p2 = os.path.join(d, '2.png'); [ (im := Image.new('RGB', (250,150), 'white'), ImageDraw.Draw(im).rectangle([20,20,120,120], fill=c), im.save(p)) for p, c in [(p1, 'red'), (p2, 'blue')] ]; lvls = iter(['FULLY_CORRECT', 'INCORRECT']); res = ve.evaluate_visual_evidence({'criterion': 'PQ', 'description': 'power query'}, [p1, p2], {}, vision_fn=lambda _: {'candidate_result_level': next(lvls), 'reason': 'ok', 'findings': []}); assert res['candidate_result_level'] == 'INCORRECT', res; print('P5_OK')`
  ]);
  assert(p5Check.stdout.includes('P5_OK'));
  console.log('✅ PBIR_FOLDER safe fallback & worst-rank multi-screenshot aggregation verified');

  console.log('ALL POWERBI TESTS PASSED');
  process.exit(0);
}

runTests().catch((e) => {
  console.error(e);
  process.exit(1);
});
