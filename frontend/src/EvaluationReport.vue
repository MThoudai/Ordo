<script setup>
import { computed, reactive, ref, watch } from 'vue'
import EvaluationEvidence from './EvaluationEvidence.vue'
import EvaluationExperiment from './EvaluationExperiment.vue'

const props = defineProps({ result: { type: Object, required: true }, busy: Boolean })
const emit = defineEmits(['review', 'retry-case'])
const special = computed(() => props.result.special)
const memory = computed(() => props.result.memory)
const crossSession = computed(() => memory.value?.results?.find(row => row.case_id === 'cross_session'))
const lastTurnTime = computed(() => props.result.results?.findLast(row => row.metadata?.trace?.timestamp)?.metadata.trace.timestamp)
const diagnostics = computed(() => special.value?.diagnostics || {})
const names = {
  intent: '意图识别', route_fixed: '固定意图路由', route_linked: '识别联动路由',
  retrieval: '证据检索', answer: '固定角色回答', experiment: '检索对照实验',
  follow_up: '同会话追问', switch_topic: '切换话题', compression: '长对话压缩',
  cross_session: '跨会话召回', isolation: '用户隔离', continuity: '上下文承接', entities: '实体保留',
  history: '历史消息', route: '角色选择', project: '项目编号', error_code: '错误码', old_error_ignored: '旧错误已排除',
  recent: '近期消息', episodic: '情景记忆', profile: '用户画像', working_isolated: '短期记忆隔离',
  marker_written: '验证标记写入', no_cross_user_data: '无跨用户数据', agent: '角色', tools: '工具',
  primary: '主角色', helpers: '辅助角色', role_set: '角色集合', clarification: '程序澄清',
  general: '通用', collaboration: '协作', technical: '技术', escalation: '人工交接',
  relevance: '相关性', accuracy: '准确率', completeness: '完整性', helpfulness: '帮助性', overall: '均分',
  intent_accuracy: '意图准确率', macro_f1: 'Macro-F1', correct: '完整正确', partial: '部分正确', wrong: '错误',
  llm: '模型', embedding: '向量', pattern: '规则', routing: '路由', generation: '生成',
  rerank: '重排', composition: '合成', unverified: '待核实', rewrite: '查询改写',
  total: '题数', passed: '通过数', reviewed: '已复核', pending: '待复核',
  primary_accuracy: '主角色准确率', helper_precision: '辅助精确率', helper_recall: '辅助召回率',
  exact_match: '主辅完全匹配', role_set_match: '角色集合匹配', recall_at_5: 'Recall@5', hit_at_5: 'Hit@5',
  all_evidence_at_5: '证据全覆盖', mrr_at_5: 'MRR@5', missed_clarification: '漏澄清', extra_clarification: '多澄清',
  code_sha256: '代码 SHA-256', answer_model: '答题模型', bundled_knowledge_sha256: '内置知识库 SHA-256',
  retrieval_sha256: '检索实现 SHA-256', intent_embedding: '意图向量', intent_model: '意图模型',
}
const label = key => Object.hasOwn(names, key) ? names[key] : key
const routes = ['route_fixed', 'route_linked']
const roles = list => list == null ? '未标注' : list.map(label).join('、') || '无'
const bool = value => value == null ? '未标注' : value ? '是' : '否'
const pct = value => value == null ? '无适用样本' : (value * 100).toFixed(2).replace(/\.?0+$/, '') + '%'
const score = value => value == null ? '—' : Number(value).toFixed(4)
const delta = value => (value > 0 ? '+' : '') + Number(value.toFixed(5))
const json = value => JSON.stringify(value, null, 2)
const time = value => value && Number.isFinite(Date.parse(value)) ? new Date(value).toLocaleString('zh-CN') : ''
const changed = comparison => Object.entries(comparison.deltas || {}).filter(([, value]) => value !== 0)
const routeRates = {
  primary_accuracy: 'primary_total', helper_precision: 'helper_selected', helper_recall: 'helper_expected',
  exact_match: 'exact_total', role_set_match: 'role_set_total'
}
const versionSets = computed(() => [
  ['综合', props.result.versions], ['专项', special.value?.versions], ['记忆', memory.value?.versions]
].filter(([, info]) => info && Object.keys(info).length))
const summary = computed(() => {
  const m = special.value?.metrics || {}
  const cards = []
  function add(title, values) { cards.push({ title, values }) }
  if (m.intent) {
    const t = m.intent
    add('意图识别', [['准确率', pct(t.accuracy), t.correct + ' / ' + t.total], ['Macro-F1', score(t.macro_f1)]])
  }
  for (const s of routes) {
    const t = m[s]
    if (!t) continue
    add(label(s), [['通过题数', t.passed + ' / ' + t.total], ['仅核对角色', t.role_passed + ' / ' + t.role_total],
      ...Object.entries(routeRates).map(([key, denominator]) => [label(key), pct(t[key]), '分母 ' + t[denominator]]),
      ['漏澄清 / 多澄清', t.missed_clarification + ' / ' + t.extra_clarification, '标注 ' + t.clarification_total + ' 题']])
  }
  if (m.retrieval) {
    const t = m.retrieval
    add('证据检索', [['Recall@5', pct(t.recall_at_5), t.total + ' 题'], ['Hit@5', pct(t.hit_at_5), t.hit_count + ' / ' + t.total],
      ['证据全覆盖', pct(t.all_evidence_at_5), t.all_evidence_count + ' / ' + t.total], ['MRR@5', score(t.mrr_at_5), t.total + ' 题']])
  }
  if (m.answer) {
    const t = m.answer
    add('固定角色回答', [['完整正确率', t.accuracy == null ? '尚未出分' : pct(t.accuracy)], ['复核进度', t.reviewed + ' / ' + t.total],
      ['完整正确', t.correct], ['部分正确', t.partial], ['错误', t.wrong], ['待复核', t.pending]])
  }
  if (memory.value) add('记忆命中率', Object.entries(memory.value.metrics).map(([k, v]) => [label(k), pct(v.rate), v.hits + ' / ' + v.total]))
  return cards
})

const filter = ref('all')
const query = ref('')
const page = ref(0)
const openKey = ref('')
const pageSize = 12
const drafts = reactive(new Map())
function draft(item) {
  const key = item.case_id + item.answer_sha256
  if (!drafts.has(key)) drafts.set(key, { verdict: '', reason: '' })
  return drafts.get(key)
}
function review(item) {
  const { verdict, reason } = draft(item)
  if (props.busy || !verdict || !reason.trim()) return
  emit('review', [{ case_id: item.case_id, answer_sha256: item.answer_sha256, verdict, reason: reason.trim() }])
}
const rows = computed(() => {
  const data = []
  function push(source, items = []) {
    for (const item of items) {
      const id = item.case_id || item.metadata?.case_id || item.test_id
      const pending = item.answer?.score === 'pending'
      const failed = item.passed === false || item.intent?.passed === false || item.retrieval?.all_evidence_at_5 === false
        || routes.some(r => item[r]?.passed === false) || ['partial', 'wrong'].includes(item.answer?.score)
        || !!item.experiment?.failures?.length
      const title = item.metadata?.question || item.message || item.question ||
        (item.test_id === 'intent_recognition' ? '意图识别汇总' : item.detail || label(id))
      const state = item.critical ? '隔离异常' : item.metadata?.judge_failed ? '评分失败'
        : failed ? '未通过' : pending ? '待复核' : item.experiment ? '已对照'
          : item.answer ? label(item.answer.score) : item.retrieval?.score === null && !item.intent && !item.route_fixed && !item.route_linked ? '无适用样本' : '通过'
      data.push({ item, source, id, title, pending, failed, state, meta: item.metadata, trace: item.metadata?.trace,
        key: source + ':' + (item.test_id || id) })
    }
  }
  push('综合', props.result.results)
  push('专项', special.value?.results)
  push('记忆', memory.value?.results)
  return data
})
const filters = computed(() => [
  ['all', '全部', rows.value.length], ['failed', '未通过', rows.value.filter(r => r.failed).length],
  ...(special.value?.metrics.answer ? [['pending', '待复核', rows.value.filter(r => r.pending).length]] : [])
])
const matches = computed(() => rows.value.filter(row => (filter.value === 'all' || row[filter.value])
  && (row.id + ' ' + row.title).toLowerCase().includes(query.value.trim().toLowerCase())))
const pages = computed(() => Math.ceil(matches.value.length / pageSize))
const visible = computed(() => matches.value.slice(page.value * pageSize, (page.value + 1) * pageSize))
watch([filter, query], () => { page.value = 0; openKey.value = '' })
watch(pages, n => { page.value = Math.max(0, Math.min(page.value, n - 1)) })
watch(page, () => { openKey.value = '' })
</script>

<template>
  <div class="report">
    <section v-if="result.pass_rate != null" class="panel">
      <div class="bar">
        <h3>综合对话</h3>
        <span v-if="result.dataset_version">题集 {{ result.dataset_version }}</span>
        <small v-if="result.timestamp">评测时间 {{ time(result.timestamp) }}</small>
        <small v-else-if="lastTurnTime">最后一轮记录时间 {{ time(lastTurnTime) }}</small>
      </div>
      <div class="bar">
        <strong class="hero">{{ result.valid_total === 0 ? '无有效评分' : pct(result.pass_rate) }}</strong><b>通过率</b>
        <span>通过 {{ result.passed }} / {{ result.valid_total ?? result.total }} 个有效条目</span>
        <span>共 {{ result.total }} 条 · 评分失败 {{ result.evaluation_errors || 0 }} 条</span>
      </div>
      <p class="muted">意图识别整批计一条，对话按轮计分。评分失败的条目不计入通过率。</p>
      <h4 v-if="Object.keys(result.avg_scores || {}).length">平均分（0～1）</h4>
      <div class="stats">
        <div v-for="(value, key) in result.avg_scores" :key="key">
          <span>{{ key === 'accuracy' ? '准确性' : label(key) }}</span>
          <strong>{{ score(value) }}</strong>
          <meter v-if="value != null" :value="value" max="1" :aria-label="label(key)" />
        </div>
      </div>
      <p v-if="result.regression_note">{{ result.regression_note }}</p>
      <p v-else-if="result.regression_note === '' && !result.regressions?.length" class="success">与基线相比，未检测到退化。</p>
      <p v-for="text in result.regressions" :key="text" class="danger">退化　{{ text }}</p>
      <h4>评测建议</h4>
      <p v-for="text in result.recommendations" :key="text">{{ text }}</p>
      <p v-if="!result.recommendations?.length">本次没有额外建议。</p>
    </section>

    <section v-if="memory || special" class="panel">
      <div class="bar">
        <h3>{{ memory ? '记忆测试' : special.metrics.experiment ? '检索对照' : special.mode === 'live' ? '当前版本专项评测' : special.versions?.source === '示例记录' ? '模拟记录复算' : '历史记录复算' }}</h3>
        <span>{{ (memory || special).dataset_version }}</span>
        <span>{{ (memory || special).completed }} / {{ (memory || special).total }} {{ memory ? '个场景' : '题' }}</span>
        <span>模型调用 {{ (memory || special).model_calls }} 次</span>
      </div>
      <p class="muted"><span v-if="(memory || special).timestamp">{{ special?.mode === 'replay' ? '复算时间' : '评测时间' }} {{ time((memory || special).timestamp) }} · </span>
        {{ ({complete:'已完成', pending_review:'待复核', partial:'未完整执行'})[(memory || special).status] }}</p>
      <p v-if="(memory || special).status === 'partial'" class="danger">
        {{ special?.stop_reason === 'budget' ? '剩余预算不足，任务已停止' : special?.stop_reason === 'rerank_fallback' ? '重排已回退，保留原基线' : '执行异常' }}
        {{ label((memory || special).failed_stage) }} {{ special?.stopped_case_id }} {{ (memory || special).error_type }}
      </p>
      <template v-if="memory">
        <p v-if="memory.critical_case_ids?.length" class="critical" role="alert">严重隔离异常 · 检测到跨用户数据　{{ memory.critical_case_ids.join('、') }}</p>
        <div v-if="crossSession" class="note">
          <strong :class="crossSession.profile_project_present ? 'success' : 'accent'">
            跨会话画像 · {{ !crossSession.profile_present ? '未读取到画像' : crossSession.profile_project_present === false ? '未保留项目号' : crossSession.profile_project_present ? '已保留项目号' : '项目号待核实' }}
          </strong>
          <p>召回历史 {{ crossSession.history_count }} 条。项目号是否出现在画像中单独记录，不参与画像一致性判定。</p>
        </div>
        <p :class="{danger: !memory.cleanup}">{{ memory.cleanup ? '测试数据已清理' : '未确认测试数据清理完成' }} {{ memory.cleanup_errors?.join('、') }}</p>
      </template>
      <div v-for="card in summary" :key="card.title" class="section">
        <h4>{{ card.title }}</h4>
        <div class="stats">
          <div v-for="[name, value, note] in card.values" :key="name">
            <span>{{ name }}</span><strong>{{ value }}</strong><small>{{ note }}</small>
          </div>
        </div>
      </div>
      <details v-if="diagnostics.intent?.confusion?.length">
        <summary>意图混淆 · {{ diagnostics.intent.confusion.length }} 种</summary>
        <p v-for="(pair, i) in diagnostics.intent.confusion" :key="i">预期 {{ pair.expected }} → 实际 {{ pair.predicted }}　{{ pair.count }} 题</p>
      </details>
      <template v-for="scope in routes" :key="scope">
        <template v-if="diagnostics[scope]">
          <p v-for="k in ['missed_clarification', 'extra_clarification']" :key="k" v-show="diagnostics[scope][k]?.length" class="danger">
            {{ label(scope) }} · {{ label(k) }}　{{ diagnostics[scope][k]?.join('、') }}
          </p>
        </template>
      </template>
      <div v-if="special?.metrics.retrieval" class="section">
        <h4>重排前后 · {{ special.metrics.retrieval.paired_total }} 题可对照</h4>
        <p class="muted">原文匹配 · 缺少对照数据 {{ special.metrics.retrieval.missing_candidates }} 题 · 重排回退 {{ special.metrics.retrieval.rerank_fallbacks }} 题 · 不计召回的边界题 {{ special.metrics.retrieval.excluded }} 题</p>
        <div v-if="special.metrics.retrieval.paired_total" class="stats">
          <div v-for="key in ['recall_at_5', 'hit_at_5', 'all_evidence_at_5', 'mrr_at_5']" :key="key">
            {{ label(key) }}
            <b>{{ score(special.metrics.retrieval['before_' + key]) }} → {{ score(special.metrics.retrieval['after_' + key]) }}</b>
          </div>
        </div>
        <p v-if="diagnostics.retrieval?.lost_evidence_case_ids?.length" class="danger">重排后丢失依据　{{ diagnostics.retrieval.lost_evidence_case_ids.join('、') }}</p>
        <p v-if="diagnostics.retrieval?.gained_evidence_case_ids?.length" class="success">重排后补回依据　{{ diagnostics.retrieval.gained_evidence_case_ids.join('、') }}</p>
        <p v-if="diagnostics.retrieval?.fallback_case_ids?.length">回退题号　{{ diagnostics.retrieval.fallback_case_ids.join('、') }}</p>
      </div>
      <div v-if="diagnostics.experiment" class="section">
        <h4>检索对照实验</h4>
        <EvaluationExperiment :data="diagnostics.experiment" :totals="special.metrics.experiment" />
      </div>
    </section>

    <section v-if="special?.comparisons || versionSets.length" class="panel">
      <h3>版本与基线</h3>
      <details v-for="(comparison, key) in special?.comparisons" :key="key">
        <summary>{{ label(key) }} · {{ comparison.baseline_timestamp ? comparison.changed_case_ids.length + ' 题变化' : comparison.note || '暂无可比基线' }}</summary>
        <p v-if="comparison.baseline_timestamp">基线时间 {{ time(comparison.baseline_timestamp) }}　{{ comparison.note }}</p>
        <p>评分规则　{{ comparison.rule }}</p>
        <p>题集指纹　{{ comparison.suite_id }}</p>
        <template v-if="comparison.baseline_timestamp">
          <p>变化题号　{{ comparison.changed_case_ids.join('、') || '无' }}</p>
          <p v-if="changed(comparison).length">本次减去基线（比率以小数表示）</p>
          <div class="bar"><span v-for="[metric, value] in changed(comparison)" :key="metric">{{ label(metric) }}　<b>{{ delta(value) }}</b></span></div>
          <pre v-if="Object.keys(comparison.baseline_versions || {}).length">{{ json(comparison.baseline_versions) }}</pre>
        </template>
      </details>
      <details v-for="[source, versions] in versionSets" :key="source">
        <summary>{{ source }}版本记录</summary>
        <p v-if="source === '综合'">题集指纹　{{ result.suite_id }}</p>
        <p v-for="(value, key) in versions" :key="key">{{ label(key) }}　{{ value }}</p>
      </details>
    </section>

    <section class="panel">
      <div class="bar">
        <h3>逐项记录</h3>
        <input v-model="query" type="search" placeholder="搜索题号或问题" aria-label="搜索题号或问题" />
      </div>
      <div class="bar filters">
        <button v-for="[key, name, count] in filters" :key="key" type="button" class="quiet-button"
          :aria-pressed="filter === key" @click="filter = key">{{ name }} {{ count }}</button>
      </div>
      <p v-if="!visible.length" class="muted">没有符合条件的记录。</p>
      <article v-for="{ key, source, item, id, title, pending, failed, state, meta, trace } in visible" :key="key">
        <button class="row-head" type="button" :aria-expanded="openKey === key" @click="openKey = openKey === key ? '' : key">
          <span aria-hidden="true">{{ openKey === key ? '−' : '+' }}</span>
          <span><small>{{ source }} · {{ id }} {{ meta?.case_id ? item.test_id : '' }}</small>{{ title }}</span>
          <span :class="failed ? 'danger' : pending ? 'accent' : 'success'">{{ state }}{{ failed && pending ? ' · 待复核' : '' }}</span>
        </button>
        <div v-if="openKey === key" class="detail">
          <template v-if="source === '综合'">
            <p>{{ item.detail }}</p>
            <div class="bar">
              <span v-for="(value, k) in item.scores" :key="k">{{ label(k) }} {{ score(value) }}</span>
              <span v-for="(ok, k) in meta?.deterministic_checks" :key="k" :class="ok ? 'success' : 'danger'">{{ label(k) }} {{ ok ? '通过' : '未通过' }}</span>
            </div>
            <p v-if="meta?.judge_failed" class="danger">评分失败　{{ meta.judge_error }}</p>
            <template v-if="meta?.cases">
              <p v-for="(c, i) in meta.cases" :key="i" :class="{ danger: c.expected !== c.predicted }">
                {{ c.message }}　预期 {{ c.expected }} · 实际 {{ c.predicted }}
              </p>
            </template>
            <template v-else>
              <p>意图 {{ meta?.intent || '待核实' }} · 主答 {{ label(trace?.primary || meta?.agent_type) || '待核实' }} · 辅助 {{ roles(trace?.helpers) }}</p>
              <p class="muted">{{ time(trace?.timestamp) }} {{ trace?.reason }}</p>
              <div v-if="trace?.findings?.length" class="note">
                <b>排查提示</b>
                <p v-for="(f, i) in trace.findings" :key="i">
                  {{ label(f.stage) }} · {{ f.detail }} {{ f.span }} {{ f.tool_use_id }}
                  <span v-for="call in f.calls" :key="call.tool_use_id">{{ label(call.agent_type) }} {{ call.tool_use_id }}</span>
                </p>
                <small>{{ trace.match_rule }}</small>
              </div>
              <p v-if="!trace?.roles?.length" class="muted">待核实，缺少本轮角色和工具记录。</p>
              <section v-for="(role, i) in trace?.roles" :key="i" class="section">
                <h4>{{ label(role.agent_type) }}角色 {{ role.success ? '' : '· 执行异常' }}</h4>
                <p v-if="!role.tools?.length" class="muted">没有工具调用记录。</p>
                <details v-for="(tool, j) in role.tools" :key="j">
                  <summary>
                    {{ tool.tool_name }} · {{ tool.success && tool.result_success !== false ? '成功' : '失败' }}
                    {{ tool.request_cache_hit || tool.cached ? ' · 缓存命中' : '' }} {{ tool.latency_ms != null ? tool.latency_ms + ' ms' : '' }}
                  </summary>
                  <small>{{ tool.tool_use_id }}</small>
                  <pre>{{ json(tool.input) }}</pre>
                  <p v-if="tool.error" class="danger">{{ tool.error }}</p>
                  <EvaluationEvidence v-if="tool.retrieval" :record="tool.retrieval" />
                  <p v-else-if="tool.tool_name === 'search_knowledge_base'">待核实，缺少检索原文。</p>
                  <pre v-else-if="tool.output">{{ json(tool.output) }}</pre>
                </details>
                <p class="answer">{{ role.answer || '角色答复待核实' }}</p>
              </section>
              <h4>最终回复</h4>
              <p class="answer">{{ trace?.final_answer || meta?.response || '缺少最终回复' }}</p>
            </template>
          </template>

          <template v-if="source === '记忆'">
            <p v-if="item.critical" class="critical">跨用户读取　{{ item.leaked_fields.join('、') }}</p>
            <p v-if="item.primary">主答 {{ label(item.primary) }} · 辅助 {{ roles(item.helpers) }} · {{ item.intent }}</p>
            <div class="bar">
              <span v-for="(ok, k) in item.checks" :key="k" :class="ok ? 'success' : 'danger'">{{ label(k) }} {{ ok ? '通过' : '未通过' }}</span>
            </div>
            <p v-if="item.summary" class="answer">保留近期消息 {{ item.recent_count }} 条　{{ item.summary }}</p>
            <template v-if="item.profile_present != null">
              <p>召回历史 {{ item.history_count }} 条 · 画像存在 {{ bool(item.profile_present) }} · 画像保留项目号 {{ bool(item.profile_project_present) }}</p>
              <small>是否保留项目号单独记录，不影响画像检查结果。</small>
              <pre>{{ json(item.retrieved_profile) }}</pre>
            </template>
          </template>

          <template v-if="source === '专项'">
            <div v-if="item.intent || item.replay?.intent" class="section">
              <h4>意图识别</h4>
              <p>预期 {{ item.intent?.expected || '未标注' }} · 实际 {{ item.replay.intent.predicted }}</p>
              <p v-for="(v, k) in item.replay.intent.candidates" :key="k">
                {{ label(k) }}　{{ v?.intent ?? v }} {{ v?.confidence != null ? pct(v.confidence) : '' }} {{ v?.reasoning }}
              </p>
            </div>
            <template v-for="scope in routes" :key="scope">
              <div v-if="item[scope]" class="section">
                <h4>{{ label(scope) }} · {{ item[scope].passed ? '通过' : '未通过' }}</h4>
                <p>预期　主答 {{ label(item[scope].expected_primary) || '未标注' }} · 辅助 {{ roles(item[scope].expected_helpers) }} · 澄清 {{ bool(item[scope].expected_clarification) }}</p>
                <p v-if="item[scope].expected_roles">预期角色集合　{{ roles(item[scope].expected_roles) }}</p>
                <p>实际　主答 {{ label(item[scope].score.primary) }} · 辅助 {{ roles(item[scope].score.helpers) }} · 澄清 {{ bool(item[scope].score.clarification) }}</p>
                <p>{{ item.replay[scope].reason }}</p>
                <div class="bar"><span v-for="(ok, k) in item[scope].checks" :key="k" :class="ok ? 'success' : 'danger'">{{ label(k) }} {{ ok ? '通过' : '未通过' }}</span></div>
                <details><summary>路由输入与决策</summary><pre>{{ json(item[scope].fixed_intent) }} {{ json(item.replay[scope]) }}</pre></details>
              </div>
            </template>
            <EvaluationExperiment v-if="item.experiment" :data="item.experiment" />
            <EvaluationEvidence v-if="item.retrieval || item.answer" :record="item.replay" :evidence="item.retrieval" />
            <div v-if="item.answer" class="section">
              <h4>{{ label(item.answer.agent) }}角色回答 · {{ label(item.answer.score) }}</h4>
              <p class="answer">{{ item.replay.answer }}</p>
              <p><b>复核标准</b>　{{ item.answer.rubric }}</p>
              <small>答案 SHA-256　{{ item.answer_sha256 }}</small>
              <p v-if="item.answer.review">判定理由　{{ item.answer.review.reason }}</p>
              <form v-if="pending" @submit.prevent="review(item)">
                <label>判定
                  <select v-model="draft(item).verdict" :disabled="busy" required>
                    <option value="" disabled>选择判定</option>
                    <option v-for="verdict in ['correct','partial','wrong']" :key="verdict" :value="verdict">{{ label(verdict) }}</option>
                  </select>
                </label>
                <label>判定理由<textarea v-model="draft(item).reason" :disabled="busy" required maxlength="16000" placeholder="说明覆盖或遗漏了哪些要点" /></label>
                <div class="bar">
                  <button type="submit" :disabled="busy || !draft(item).verdict || !draft(item).reason.trim()">提交复核</button>
                  <small>提交后无法修改本次判定。</small>
                </div>
              </form>
            </div>
            <button class="quiet-button retry" type="button" :disabled="busy" @click="emit('retry-case', item.case_id)">单独重测此题</button>
          </template>
        </div>
      </article>
      <nav v-if="pages > 1" class="bar pager" aria-label="报告分页">
        <button type="button" class="quiet-button" :disabled="!page" @click="page--">上一页</button>
        <span>{{ page + 1 }} / {{ pages }} 页 · {{ matches.length }} 条</span>
        <button type="button" class="quiet-button" :disabled="page + 1 >= pages" @click="page++">下一页</button>
      </nav>
    </section>
  </div>
</template>

<style scoped>
.report {
  display: grid; grid-template-columns: minmax(0, 1fr); gap: 14px;
  min-width: 0; width: 100%; font-size: 14px; line-height: 1.65; overflow-wrap: anywhere;
  font-variant-numeric: tabular-nums; color: var(--text);
}
.panel { min-width: 0; background: var(--panel); padding: clamp(14px, 2vw, 24px); border: 1px solid var(--line); border-radius: 14px; }
h3, h4, p { margin: 0; }
h3 { font-size: 17px; font-weight: 700; }
h4 { margin: 10px 0 6px; font-size: 15px; }
p { margin: 6px 0; }
small { color: var(--muted); font-size: 13px; }
.bar { display: flex; flex-wrap: wrap; gap: 8px 16px; align-items: center; }
.bar > * { min-width: 0; }
.hero { color: var(--accent-strong); font-size: 32px; line-height: 1.5; }
.section { border-top: 1px solid var(--line); padding: 6px 0; margin-top: 12px; }
.stats { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(130px, 100%),1fr)); gap: 14px; margin: 10px 0; }
.stats > div { display: grid; align-content: start; gap: 2px; color: var(--text-soft); }
.stats strong { font-size: 19px; color: var(--text); }
.stats b { font-size: 14px; color: var(--text); }
meter { width: 100%; height: 9px; accent-color: var(--accent); }
summary { padding: 8px 0; cursor: pointer; color: var(--accent-strong); font-weight: 600; }
details { margin: 6px 0; }
pre { font-size: 13px; white-space: pre-wrap; overflow-wrap: anywhere; max-height: 320px; overflow-y: auto; background: var(--panel-2); padding: 12px; border-radius: 8px; }
input[type="search"] { flex: 0 1 260px; margin-left: auto; padding: 8px 12px; }
.filters { margin: 14px 0; gap: 6px; }
.quiet-button { min-height: 34px; padding: 5px 12px; font-weight: 600; }
button[aria-pressed="true"] { background: var(--accent-soft); border-color: var(--accent); color: var(--accent-strong); }
article { border-top: 1px solid var(--line); }
.row-head { display: grid; width: 100%; align-items: center; grid-template-columns: 16px minmax(0,1fr) auto; gap: 10px;
  background: transparent; color: var(--text); padding: 13px 4px; text-align: left; font-weight: 600; }
.row-head:hover:not(:disabled), .row-head[aria-expanded="true"] { background: var(--panel-2); box-shadow: none; }
.row-head span:first-child { font-size: 20px; color: var(--accent); }
.row-head small { display: block; margin-bottom: 3px; font-weight: 500; }
.detail { padding: 12px clamp(2px, 2vw, 24px) 18px; }
.detail > .section:first-child { border: 0; margin-top: 0; padding-top: 0; }
.answer { white-space: pre-wrap; padding: 12px 14px; border: 1px solid var(--line); border-radius: 10px; }
.critical, .note { border-radius: 8px; padding: 12px; margin: 12px 0; }
.critical { color: var(--red); background: var(--red-soft); border: 1px solid var(--red); font-weight: 700; }
.note { background: var(--panel-2); }
.accent { color: var(--accent-strong); }
.retry { margin-top: 14px; }
form { display: grid; gap: 12px; padding-top: 14px; }
select { color: var(--text); font: inherit; padding: 8px; margin-left: 12px; background: var(--panel); border: 1px solid var(--line); border-radius: 8px; }
textarea { display: block; margin-top: 6px; }
.pager { justify-content: center; border-top: 1px solid var(--line); padding-top: 16px; }
@media(max-width: 620px) {
  .stats { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .row-head { grid-template-columns: 12px minmax(0,1fr); gap: 4px 8px; }
  .row-head span:last-child { grid-column: 2; }
  input[type="search"] { flex-basis: 100%; }
  .pager { gap: 6px; }
  .quiet-button { padding: 5px 8px; }
}
</style>
