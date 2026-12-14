<script setup>
import { computed, nextTick, onBeforeUnmount, ref, shallowRef, watch } from 'vue'
import EvaluationReport from './EvaluationReport.vue'
import { planEvaluation, runEvaluation, submitReviews } from './lib/backends'
import { buildSpecialPayload, parseDialog, parseSuite, replayPayload, sampleSuite, SCOPE_NAMES } from './lib/evaluationInput'
import { buildEvaluationPayload } from './lib/presentation'
import { createRequestState } from './lib/requestState'

const props = defineProps({ settings: { type: Object, required: true }, busy: Boolean, active: Boolean })
const emit = defineEmits(['busy', 'notify'])
const requests = createRequestState(props.settings)
const tabs = { dialog: '对话回归', special: '专项评测', experiment: '检索对照', memory: '记忆验证' }
const scenarios = ['连续追问', '切换话题', '长对话压缩', '跨会话召回', '用户隔离']
const stages = ['纯向量', '纯 BM25', '混合检索', '加入查询改写', '加入重排']
const tab = ref('dialog')
const mode = ref('replay')
const dialog = shallowRef(buildEvaluationPayload())
const dialogName = ref('')
const suite = shallowRef(sampleSuite())
const scopes = ref([...suite.value.scopes])
const caseId = ref('')
const budget = ref(0)
const combine = ref(false)
const plan = shallowRef(null)
const planError = ref('')
const error = ref('')
const reviewError = ref('')
const refresh = ref(0)
const importing = ref(false)
const running = ref(false)
const progress = shallowRef(null)
const history = shallowRef([])
const selected = ref('')
const controls = ref(null)
const output = ref(null)
const upload = ref(null)
const reviewFile = ref(null)
const selectedReport = computed(() => history.value.find(job => job.id === selected.value))
const locked = computed(() => props.busy || running.value || importing.value)
const experiment = computed(() => tab.value === 'experiment')
const hasSuite = computed(() => experiment.value || tab.value === 'special')
const replay = computed(() => tab.value === 'special' && mode.value === 'replay')
const available = computed(() => suite.value.cases.filter(c => !experiment.value || c.evidence_groups?.length))
const applicable = computed(() => {
  const item = caseId.value && available.value.find(c => c.case_id === caseId.value)
  return (item?.scopes || suite.value.scopes).filter(key => key !== 'experiment')
})
const dialogPreview = computed(() => dialog.value.dialog_cases?.length ? dialog.value.dialog_cases : dialog.value.intent_cases)
const combined = computed(() => tab.value === 'special' && !replay.value && combine.value)
const simple = computed(() => tab.value === 'dialog' && !dialogName.value)
const estimate = computed(() => plan.value?.special || plan.value?.memory)
const canRun = computed(() => !locked.value && plan.value && !planError.value && !error.value &&
  estimate.value?.within_budget !== false && plan.value.memory?.configured !== false)
const runLabel = computed(() => {
  if (running.value) return progress.value?.status === 'queued' ? '排队中…' : '运行中…'
  if (simple.value) return '运行单轮评测'
  if (replay.value) return '重放已有记录'
  return combined.value ? '运行回归和专项' : '运行' + tabs[tab.value]
})

function bodyForSelection() {
  if (tab.value === 'dialog') return dialog.value
  if (tab.value === 'memory') return { memory: { max_model_calls: 4 } }
  const payload = buildSpecialPayload(suite.value, {
    mode: replay.value ? 'replay' : 'live', scopes: experiment.value ? ['experiment'] : scopes.value,
    budget: budget.value, caseId: caseId.value
  })
  return combined.value ? { ...dialog.value, ...payload } : payload
}

function explain(err) {
  const detail = err.data?.detail
  if (Array.isArray(detail)) return detail.slice(0, 4).map(d => [d.loc?.join('.'), d.msg].join(' ')).join(' · ').slice(0, 800)
  if (typeof detail === 'string') return detail.slice(0, 800)
  if (err.terminal) return err.message
  return '请求未完成，请检查后端连接和评测权限。'
}

// 只提交已通过预检的那份请求。旧预检即便后返回也不能解锁新选择。
let prepared
watch([() => props.active, tab, mode, suite, scopes, caseId, budget, combine, dialog, refresh], (_, __, cleanup) => {
  plan.value = null
  planError.value = ''
  if (!props.active) return
  const req = requests.begin('plan')
  try { prepared = bodyForSelection() } catch (err) { planError.value = err.message; return }
  if (simple.value) {
    plan.value = { orchestrator: { intent_cases: prepared.intent_cases.length, dialog_cases: prepared.dialog_cases.length } }
    return
  }
  const body = prepared
  const timer = setTimeout(async () => {
    try {
      const next = await planEvaluation(req.backend, req.settings, body)
      if (req.isCurrent()) plan.value = next
    } catch (err) { if (req.isCurrent()) planError.value = explain(err) }
  }, 240)
  cleanup(() => clearTimeout(timer))
}, { immediate: true })

function resetSelection() {
  caseId.value = ''
  budget.value = 0
  combine.value = false
  error.value = ''
}
function changeTab(next) {
  if (locked.value || next === tab.value) return
  tab.value = next
  resetSelection()
}
function setSuite(input) {
  resetSelection()
  suite.value = input
  scopes.value = input.scopes.filter(s => s !== 'experiment')
  if (!scopes.value.length) tab.value = 'experiment'
  mode.value = input.mode === 'live' ? 'live' : 'replay'
}
function resetExamples() {
  if (hasSuite.value) setSuite(sampleSuite())
  else { dialogName.value = ''; dialog.value = buildEvaluationPayload(); error.value = '' }
}
function download(data, name) {
  const url = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' }))
  const link = document.createElement('a')
  link.href = url
  link.download = 'ordo-' + name + '.json'
  link.click()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}
async function importFile(event, review = false) {
  const file = event.target.files?.[0]
  event.target.value = ''
  if (!file || locked.value) return
  const req = requests.begin('import')
  const issue = review ? reviewError : error
  issue.value = ''
  importing.value = true
  try {
    if (file.size > 8 * 1024 * 1024) throw new Error('请选择不超过 8 MiB 的 JSON 文件。')
    const text = await file.text()
    if (!req.isCurrent()) return
    if (review) {
      const input = JSON.parse(text)
      const reviews = Array.isArray(input) ? input : input?.reviews
      if (!Array.isArray(reviews) || !reviews.length) throw new Error('请导入含 reviews 数组的复核文件。')
      await submitReview(reviews)
    } else if (hasSuite.value) {
      setSuite(parseSuite(text))
    } else {
      dialog.value = parseDialog(text)
      dialogName.value = file.name
    }
  } catch (err) {
    if (req.isCurrent()) issue.value = err instanceof SyntaxError || err instanceof TypeError ? '文件格式不正确，请参照下载的 JSON 题集。' : err.message
  } finally { if (req.isCurrent()) importing.value = false }
}

async function run() {
  if (!canRun.value) return
  const req = requests.begin('run')
  const body = prepared
  const title = replay.value ? '历史重放' : combined.value ? '回归和专项' : tabs[tab.value]
  running.value = true
  progress.value = null
  reviewError.value = ''
  emit('busy', true)
  try {
    const result = await runEvaluation(req.backend, req.settings, body, {
      isCurrent: req.isCurrent, onProgress: job => { if (req.isCurrent()) progress.value = job }
    })
    if (!req.isCurrent() || !result) return
    const job = progress.value
    const id = job?.job_id || String(Date.now())
    const time = new Date(job?.created_at ? job.created_at * 1000 : Date.now()).toLocaleTimeString('zh-CN', { hour12: false })
    const name = [time, title, body.special?.dataset_version, caseId.value].filter(Boolean).join(' · ')
    history.value = [{ id, name, body, result }, ...history.value].slice(0, 10)
    selected.value = id
    await nextTick()
    if (props.active) output.value?.scrollIntoView({ block: 'start' })
    else emit('notify', '评测报告已生成')
  } catch (err) {
    if (req.isCurrent()) error.value = explain(err)
  } finally {
    if (req.isCurrent()) {
      running.value = false
      progress.value = null
      emit('busy', false)
      if (!dialogName.value && body.dialog_cases) dialog.value = buildEvaluationPayload()
    }
  }
}

async function submitReview(reviews) {
  const saved = selectedReport.value
  if (!saved || props.busy) return
  const req = requests.begin('review')
  reviewError.value = ''
  emit('busy', true)
  try {
    const updated = await submitReviews(req.backend, req.settings, saved.id, reviews)
    if (!req.isCurrent()) return
    history.value = history.value.map(job => job.id === saved.id ? { ...job, result: updated.result } : job)
    emit('notify', '已更新 ' + reviews.length + ' 条复核记录')
  } catch (err) { if (req.isCurrent()) reviewError.value = explain(err) }
  finally { if (req.isCurrent()) emit('busy', false) }
}
function selectRetry(id) {
  const spec = selectedReport.value.body.special
  setSuite(spec)
  tab.value = spec.scopes.includes('experiment') ? 'experiment' : 'special'
  caseId.value = id
  mode.value = 'live'
  controls.value?.scrollIntoView({ block: 'start' })
  emit('notify', '已选中单题，请检查评测项与预算后运行')
}
watch(selected, () => { reviewError.value = '' })
watch(() => [props.settings.backend, props.settings.endpoints[props.settings.backend], props.settings.apiToken], () => {
  requests.invalidate()
  history.value = []
  selected.value = ''
  progress.value = null
  running.value = importing.value = false
  emit('busy', false)
  tab.value = 'dialog'
  dialogName.value = ''
  dialog.value = buildEvaluationPayload()
  setSuite(sampleSuite())
})
onBeforeUnmount(() => requests.invalidate())
</script>

<template>
  <section class="page page-evaluation">
    <header class="page-heading">
      <div class="heading-copy"><span class="kicker">问答质量</span><h1>评测中心</h1></div>
      <button v-if="selectedReport" class="quiet-button" @click="output.scrollIntoView()">查看报告 · {{ history.length }}</button>
    </header>

    <div ref="controls" class="controls">
      <nav aria-label="评测范围" class="modes">
        <button v-for="(text, id) in tabs" :key="id" :aria-pressed="tab === id"
          :disabled="locked" @click="changeTab(id)">{{ text }}</button>
      </nav>
      <div class="setup">
        <div class="workspace-card config">
          <div class="line">
            <h2>{{ tab === 'dialog' ? (dialogName || '单轮问答') : tab === 'memory' ? '三级记忆读写' : suite.dataset_version }}</h2>
            <div v-if="tab !== 'memory'" class="actions">
              <input hidden ref="upload" type="file" accept=".json,application/json" @change="importFile($event)" />
              <button class="quiet-button" :disabled="locked" @click="upload.click()">导入题集</button>
              <button class="quiet-button" @click="download(hasSuite ? { special: suite } : dialog, 'suite')">下载题集</button>
              <button v-if="hasSuite || dialogName" class="quiet-button" :disabled="locked" @click="resetExamples">恢复示例</button>
            </div>
          </div>
          <template v-if="tab === 'dialog'">
            <p>{{ simple ? '每个问题分别测试意图识别和单轮回答。' : '按导入的意图和对话题集运行，展开报告可查看每轮实际记录。' }}</p>
            <ol class="items">
              <li v-for="(item, i) in dialogPreview.slice(0, 5)" :key="i">
                <small>{{ String(i + 1).padStart(2, '0') }}</small>
                <span>{{ item?.turns?.join?.(' → ') || item?.question || item?.message }}</span>
              </li>
            </ol>
            <p>可导入 JSON 格式的单轮或多轮对话。用 turns 按顺序填写多轮提问。{{ dialogPreview.length > 5 ? '这里只预览前 5 题。' : '' }}</p>
          </template>
          <template v-else-if="hasSuite">
            <p v-if="suite.source_versions?.source === '示例记录'">示例题集 · 重放使用模拟记录，用于练习排查证据遗漏和复核答案。</p>
            <p v-else>{{ suite.cases.length }} 题 · 可重新导入 JSON 题集，最多 500 题、8 MiB。</p>
            <div v-if="!experiment" class="choice">
              <button v-for="(title, key) in { replay: '历史重放', live: '当前版本' }" :key="key"
                class="quiet-button" :disabled="locked" :aria-pressed="mode === key"
                @click="mode = key; budget = 0; combine = false; error = ''">{{ title }}</button>
            </div>
            <label>选择题目
              <select v-model="caseId" :disabled="locked">
                <option value="">全部适用题目（{{ available.length }} 题）</option>
                <option v-for="item in available" :key="item.case_id" :value="item.case_id">{{ item.case_id }} · {{ item.message.slice(0, 70) }}</option>
              </select>
            </label>
            <template v-if="!experiment">
              <p v-if="!applicable.length">这份题集只含检索对照。请切换到检索对照，或导入其他专项题集。</p>
              <div v-else class="checks">
                <label class="check" v-for="key in applicable" :key="key">
                  <input type="checkbox" :value="key" v-model="scopes" :disabled="locked" />{{ SCOPE_NAMES[key] }}
                </label>
              </div>
              <p v-if="applicable.some(s => s.startsWith('route_'))">给定意图可单独检查路由规则。从原话开始则会先识别意图，再分配角色。</p>
              <p v-else-if="applicable.includes('retrieval')">召回率只统计标有原文的题目。边界题仍可参与回答复核。</p>
              <label v-if="!replay" class="check"><input type="checkbox" v-model="combine" :disabled="locked" />
                同时运行对话回归（{{ dialogName || '内置单轮题集' }}，另计模型用量）
              </label>
            </template>
            <template v-else>
              <p>仅选有参考原文的题。各组均取前 5 条，改写和重排复用前一步的结果。</p>
              <ol class="steps"><li v-for="item in stages" :key="item">{{ item }}</li></ol>
            </template>
          </template>
          <template v-else>
            <p>实际读写独立 Redis 和临时 Chroma 集合，等待摘要与用户画像写入后逐项核对。</p>
            <ol class="items"><li v-for="(item, i) in scenarios" :key="item"><small>0{{ i+1 }}</small>{{ item }}</li></ol>
            <p>跨用户读取异常会单独告警，结束后只清理本轮测试数据。</p>
          </template>
        </div>

        <aside class="workspace-card plan" aria-label="运行预览">
          <h2>运行预览</h2>
          <div aria-live="polite">
            <p v-if="!plan && !planError">正在检查评测范围…</p>
            <template v-if="plan?.orchestrator">
              <div class="stat"><span>意图样例</span><b>{{ plan.orchestrator.intent_cases }} 条</b></div>
              <div class="stat"><span>对话样例</span><b>{{ plan.orchestrator.dialog_cases }} 条</b></div>
              <p>回归会调用模型生成回答和评分，次数随对话和工具调用变化。通过率只统计有效条目。</p>
            </template>
            <template v-if="estimate">
              <div class="stat"><span>{{ tab === 'memory' ? '验证场景' : '适用题目' }}</span><b>{{ estimate.total }} {{ tab === 'memory' ? '项' : '题' }}</b></div>
              <div class="stat"><span>{{ combined ? '专项预计调用' : '预计模型调用' }}</span><b>{{ estimate.estimated_model_calls }} 次</b></div>
            <p v-if="estimate.scope_counts && !experiment" class="counts"><span v-for="(n,s) in estimate.scope_counts" :key="s">{{ SCOPE_NAMES[s] }} {{ n }}</span></p>
              <p v-if="replay" class="ok">仅复算已有记录，不调用模型。</p>
              <p v-if="plan.memory?.configured === false" class="warn">请先为后端配置独立的评测 Redis（EVAL_REDIS_URL）。</p>
            </template>
          </div>
          <label v-if="hasSuite && !replay">专项模型调用上限（次）
            <input type="number" min="0" step="1" v-model.number="budget" :disabled="locked" />
          </label>
          <p v-if="estimate?.within_budget === false" class="warn">上限不足，请缩小范围或调整调用上限。</p>
          <p v-if="tab === 'memory'">固定上限为 4 次，分别用于两次意图识别、一次摘要和一次画像更新。</p>
          <div v-if="planError || error" role="alert" class="inline-error">
            {{ error || planError }} <button class="quiet-button" :disabled="locked" @click="error = ''; refresh++">重新检查</button>
          </div>
          <div class="run">
            <p v-if="progress" role="status">任务进度　{{ progress.completed || 0 }} / {{ progress.total || '—' }}</p>
            <button :disabled="!canRun" @click="run">{{ runLabel }}</button>
          </div>
        </aside>
      </div>
    </div>

    <section ref="output" class="output" aria-label="评测报告">
      <div class="line">
        <h2>评测报告</h2>
        <div v-if="selectedReport" class="actions">
          <button class="quiet-button" @click="download(selectedReport.result, 'report-' + selected)">下载报告</button>
          <button v-if="selectedReport.result.special?.results.some(row => row.replay)" class="quiet-button"
            @click="download(replayPayload(selectedReport.body.special, selectedReport.result.special), 'replay-' + selected)">导出重放题集</button>
          <template v-if="selectedReport.result.special?.metrics.answer">
            <input hidden ref="reviewFile" type="file" accept=".json,application/json" @change="importFile($event, true)" />
            <button class="quiet-button" :disabled="locked" @click="reviewFile.click()">导入复核</button>
          </template>
        </div>
      </div>
      <template v-if="selectedReport">
        <select v-model="selected" :disabled="locked" aria-label="切换报告">
          <option v-for="job in history" :key="job.id" :value="job.id">{{ job.name }}</option>
        </select>
        <p>本页临时保留最近 10 份报告，刷新前请下载。单题复测单独出分，原始记录仍可切回查看。</p>
        <p v-if="reviewError" class="inline-error" role="alert">{{ reviewError }}</p>
        <EvaluationReport :key="selected" :result="selectedReport.result" :busy="locked" @review="submitReview" @retry-case="selectRetry" />
      </template>
      <p v-else>运行后可查看分项结果和逐题记录。首次体验可在专项评测中重放示例，模型调用为 0 次。</p>
    </section>
  </section>
</template>

<style scoped>
.page-evaluation { width: min(1250px, 100%); gap: 20px; display: flex; }
.page-heading { margin: 0; }
.controls, .output { scroll-margin-top: 92px; }
.counts { display: flex; flex-wrap: wrap; gap: 3px 15px; }
.modes, .line, .actions, .choice, .checks, .stat, .items li, .steps { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.line, .stat { justify-content: space-between; gap: 12px; }
.modes { margin-bottom: 18px; border-bottom: 1px solid var(--line); gap: 24px; }
.modes button { background: transparent; color: var(--text-soft); border: none; border-radius: 0; border-bottom: 3px solid transparent; padding: 0 2px 10px; font-size: 14px; }
.modes button:hover:not(:disabled), .modes button[aria-pressed=true] { color: var(--accent-strong); background: transparent; border-bottom-color: var(--accent); box-shadow: none; }
.setup { display: grid; grid-template-columns: minmax(0, 1.8fr) minmax(290px, 1fr); gap: 18px; }
.workspace-card { min-width: 0; padding: clamp(16px, 2vw, 26px); }
h2 { margin: 0; font-size: 18px; overflow-wrap: anywhere; }
.config p, .plan p, .output > p { color: var(--muted); font-size: 13px; line-height: 1.7; margin: 12px 0; overflow-wrap: anywhere; }
.config p:last-child { margin-bottom: 0; }
.quiet-button { min-height: 34px; padding: 0 12px; font-size: 13px; }
.choice { margin-block: 16px; gap: 4px; }
.choice button[aria-pressed=true] { color: var(--accent-strong); background: var(--accent-soft); border-color: var(--accent); }
select { min-width: 0; width: 100%; padding: 10px; border: 1px solid var(--line); border-radius: 9px; color: var(--text); background: var(--panel); font: inherit; font-size: 14px; text-overflow: ellipsis; }
.checks { gap: 0 16px; margin-top: 9px; }
.config .check { display: flex; align-items: center; font-size: 13px; }
.check input { width: 16px; height: 16px; margin: 0; accent-color: var(--accent); }
.check:has(:disabled) { opacity: .5; }
.items, .steps { list-style: none; margin: 14px 0; padding: 0; }
.items li { font-size: 14px; padding: 11px 0; border-top: 1px solid var(--line); flex-wrap: nowrap; gap: 14px; overflow-wrap: anywhere; }
.items small { color: var(--accent); font-weight: 700; font-variant-numeric: tabular-nums; }
.steps li { padding: 7px 10px; border-radius: 8px; background: var(--accent-soft); color: var(--accent-strong); font-size: 13px; }
.plan { display: flex; flex-direction: column; }
.plan h2 { margin-bottom: 6px; }
.stat { font-size: 14px; margin-top: 12px; }
.stat b { color: var(--accent-strong); font-size: 17px; }
.plan .ok { color: var(--green); }
.plan .warn, .output .inline-error { color: var(--red); }
.inline-error { margin-top: 12px; overflow-wrap: anywhere; max-height: 180px; overflow-y: auto; }
.run { margin-top: auto; padding-top: 16px; }
.run button { width: 100%; min-height: 44px; }
.output { margin-top: 8px; padding-top: 20px; border-top: 1px solid var(--line-strong); min-width: 0; }
.output > select { margin-top: 14px; }
@media (max-width: 1120px) {
  .controls, .output { scroll-margin-top: 132px; }
}
@media (max-width: 800px) {
  .setup { grid-template-columns: minmax(0, 1fr); gap: 12px; }
  .modes { gap: 0; justify-content: space-between; }
  .modes button { font-size: 13px; padding-inline: 1px; }
  .page-heading { flex-direction: row; align-items: flex-end; }
  .quiet-button { padding-inline: 9px; font-size: 12px; }
}
</style>
