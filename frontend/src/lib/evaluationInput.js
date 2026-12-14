export const SCOPE_NAMES = {
  intent: '意图识别', route_fixed: '给定意图路由', route_linked: '从原话路由',
  retrieval: '证据检索', answer: '回答复核'
}

// 用可人工核对的模拟记录演示重排遗漏和澄清。它们没有经过模型或人工评分。
export function sampleSuite() {
  function example(case_id, message, intent, primary, helpers, clarification, rubric, evidence_groups, texts, order, answer) {
    const decision = { primary, helpers, clarification }
    const candidates = texts.map((content, i) => ({ content, chunk_id: case_id + '-' + i, source: '示例记录' }))
    return {
      case_id, message, expected_intent: intent, expected_primary: primary, expected_helpers: helpers,
      expected_clarification: clarification, fixed_intent: { intent, entities: {}, urgency: 2 },
      agent: primary, rubric, evidence_groups,
      replay: {
        intent: { predicted: intent }, route_fixed: decision, route_linked: decision, answer,
        candidates, rerank_order: order, chunks: order.slice(0, 5).map(i => candidates[i]),
        diagnostics: { rerank: { status: order.length > 1 ? 'applied' : 'skipped' } }
      }
    }
  }
  return {
    dataset_version: 'ordo-example-v1', source_versions: { source: '示例记录' },
    mode: 'replay', scopes: Object.keys(SCOPE_NAMES), max_model_calls: 0,
    cases: [
      example('help', 'Ordo 在哪里？能帮我解决哪些问题？', 'product_overview', 'general', [], false,
        '给出助手入口并举例说明支持范围。', [['帮助与支持 > Ordo 智能支持中心']],
        ['帮助与支持 > Ordo 智能支持中心，可以咨询项目协作、成员权限和 API 排错。'], [0],
        '打开「帮助与支持 > Ordo 智能支持中心」，可以咨询项目协作、成员权限和 API 排错。'),
      example('access', '项目 API 返回 403 怎么查？我还要在网页邀请同事加入工作空间。', 'api_error',
        'technical', ['collaboration'], false, '说明凭据范围与项目权限，并给出邀请入口和角色要求。',
        [['项目权限', 'project:read'], ['空间管理 > 成员与邀请']],
        ['读取项目需要 project:read 和项目权限。', '空间管理 > 成员与邀请，仅空间管理员可邀请成员。',
          '开发者与 API 中心 > 凭据管理', '项目中心可查看已授权项目。', '沙箱调试台可复测。', '调用记录与配额看板'],
        [0, 2, 3, 4, 5, 1], '请核对凭据是否有 project:read，并确认调用账号对该项目有访问权限。'),
      example('unclear', '能帮我看看吗？', 'other', 'general', [], true,
        '先询问具体场景和遇到的现象。', [], [], [], '你在哪个页面遇到了问题？可以描述一下具体操作和提示吗？')
    ]
  }
}

export function parseDialog(text) {
  const input = JSON.parse(text)
  const allowed = ['dialog_cases', 'intent_cases', 'dataset_version']
  const groups = [input?.dialog_cases, input?.intent_cases]
  if (!input || Object.keys(input).some(key => !allowed.includes(key)) ||
      !groups.some(rows => Array.isArray(rows) && rows.length) ||
      groups.some(rows => rows != null && (!Array.isArray(rows) || rows.some(row => !row || typeof row !== 'object' || Array.isArray(row))))) {
    throw new Error('请导入含 intent_cases 或 dialog_cases 的对话题集。专项题集请在专项评测中导入。')
  }
  return input
}

export function parseSuite(text) {
  const input = JSON.parse(text)
  const suite = input && Object.hasOwn(input, 'special') ? input.special : input
  if (!suite?.dataset_version?.trim() || !['live', 'replay'].includes(suite.mode) ||
      !Array.isArray(suite.cases) || !suite.cases.length ||
      suite.cases.length > 500 || !Array.isArray(suite.scopes) || !suite.scopes.length ||
      (suite.scopes.includes('experiment') && (suite.scopes.length !== 1 || suite.mode !== 'live')) ||
      suite.scopes.some(s => s !== 'experiment' && !Object.hasOwn(SCOPE_NAMES, s)) ||
      suite.cases.some(c => !c?.case_id?.trim() || !c.message?.trim() ||
        (c.scopes != null && (!Array.isArray(c.scopes) || !c.scopes.length || c.scopes.some(s => !suite.scopes.includes(s)))))) {
    throw new Error('请检查题集版本、评测项和题目。每题需有题号与问题，最多 500 题。')
  }
  return suite
}

export function buildSpecialPayload(suite, { mode, scopes, budget, caseId }) {
  const experiment = scopes.includes('experiment')
  if (experiment && (scopes.length !== 1 || mode !== 'live')) throw new Error('检索对照需要单独运行当前版本。')
  if (mode === 'live' && (!Number.isSafeInteger(budget) || budget < 0)) throw new Error('调用上限请填写非负整数。')
  const used = new Set()
  const cases = []
  for (const original of suite.cases) {
    if (caseId && original.case_id !== caseId) continue
    if (experiment && !original.evidence_groups?.length) continue
    const selected = experiment ? scopes : scopes.filter(s => (original.scopes || suite.scopes).includes(s))
    if (!selected.length) continue
    selected.forEach(s => used.add(s))
    const item = { ...original }
    if (original.scopes) item.scopes = selected
    if (mode === 'live') delete item.replay
    if (mode === 'live' || !selected.includes('answer')) delete item.review
    cases.push(item)
  }
  if (!cases.length) throw new Error(experiment ? '题集中没有标注参考原文的题目。' : '请为所选题目选择适用的评测项。')
  const special = {
    dataset_version: suite.dataset_version, mode, scopes: scopes.filter(s => used.has(s)), cases,
    max_model_calls: mode === 'replay' ? 0 : budget
  }
  if (mode === 'replay' && suite.source_versions) special.source_versions = suite.source_versions
  return { special }
}

// 只带回本次实际完成的题目。最新复核跟随答案，不能借用旧题集的判定。
export function replayPayload(spec, report) {
  const originals = new Map(spec.cases.map(item => [item.case_id, item]))
  const cases = report.results.filter(row => row.replay).map(row => {
    const item = { ...originals.get(row.case_id), replay: row.replay }
    delete item.review
    if (row.answer?.review) item.review = row.answer.review
    return item
  })
  const suite = { ...spec, cases, source_versions: report.versions }
  return buildSpecialPayload(suite, { mode: 'replay', scopes: spec.scopes })
}
