<script setup>
import { reactive } from 'vue'
defineProps({ data: { type: Object, required: true }, totals: Object })
const opened = reactive({})
const labels = { vector: '向量', bm25: 'BM25', hybrid: '混合', rewrite: '混合 + 改写', rerank: '改写 + 重排' }
const pct = n => n == null ? '—' : (n * 100).toFixed(2) + '%'
const change = n => n == null ? '—' : (n > 0 ? '+' : '') + (n * 100).toFixed(2) + ' 个百分点'
</script>

<template>
  <section class="experiment">
    <p v-if="totals">
      {{ totals.paired_total }} / {{ totals.total }} 题完成全部对照 · {{ totals.failed }} 题失败 ·
      {{ totals.model_calls }} 次调用 · 输入 {{ totals.input_tokens }} / 输出 {{ totals.output_tokens }} Token ·
      {{ (totals.elapsed_ms / 1000).toFixed(2) }} 秒
    </p>
    <p v-if="(totals || data).unknown_usage_calls" class="danger">{{ (totals || data).unknown_usage_calls }} 次调用未返回用量，Token 合计仅含已知值。</p>
    <p class="scroll-note muted">左右滑动表格可查看全部指标和用量。</p>
    <div class="table-scroll" tabindex="0" aria-label="各组检索表现和成本">
      <table>
        <thead><tr><th>检索方式</th><th>Recall@5</th><th>Hit@5</th><th>全覆盖</th><th>MRR@5</th><th>耗时 ms</th><th>调用</th><th>输入 / 输出 Token</th></tr></thead>
        <tbody>
          <tr v-for="(group, name) in data.groups" :key="name">
            <th>{{ labels[name] }}</th>
            <td>{{ pct(group.recall_at_5) }}</td><td>{{ pct(group.hit_at_5) }}</td>
            <td>{{ pct(group.all_evidence_at_5) }}</td><td>{{ group.mrr_at_5?.toFixed(4) ?? '—' }}</td>
            <td>{{ group.elapsed_ms.toFixed(1) }}</td><td>{{ group.model_calls }}</td><td>{{ group.input_tokens }} / {{ group.output_tokens }}</td>
          </tr>
        </tbody>
      </table>
    </div>
    <p class="muted">各行仅计该步骤新增消耗。混合检索复用向量和 BM25 的候选，重排复用改写组的候选。</p>
    <p v-if="totals?.failed" class="muted">仅全部成功的题计入各组比较，调用总量包含失败请求。</p>
    <p v-for="(fault, index) in data.failures" :key="index" class="danger">
      {{ fault.case_id }} · {{ labels[fault.stage] || fault.stage }} · {{ fault.reason === 'fallback' ? '已回退' : fault.reason }} {{ fault.error_type }}
    </p>
    <details v-for="pair in data.comparisons" :key="pair.from + pair.to">
      <summary>{{ labels[pair.from] }} → {{ labels[pair.to] }}　召回率 {{ change(pair.deltas.recall_at_5) }}</summary>
      <p v-if="pair.from === 'bm25' && pair.to === 'rerank'">本组比较整套增强流程，不能将差异单独归因于重排。</p>
      <p>共同样本 {{ pair.total }} 题 · 全覆盖 {{ change(pair.deltas.all_evidence_at_5) }} · MRR@5 变化 {{ pair.deltas.mrr_at_5?.toFixed(4) ?? '—' }}</p>
      <p class="success">改善　{{ pair.improved_case_ids.join('、') || '无' }}</p>
      <p class="danger">退步　{{ pair.regressed_case_ids.join('、') || '无' }}</p>
      <details v-if="pair.total" @toggle="opened[pair.from + pair.to] = $event.target.open">
        <summary>逐题变化</summary>
        <div v-if="opened[pair.from + pair.to]" class="changes">
          <p v-for="(changes, id) in pair.case_deltas" :key="id">
            {{ id }} · 召回率 {{ change(changes.recall_at_5) }} · MRR@5 {{ changes.mrr_at_5.toFixed(4) }}
          </p>
        </div>
      </details>
    </details>
    <template v-if="!totals">
      <p v-for="(group, i) in data.evidence_groups" :key="i">依据 {{ i + 1 }}　{{ group.join(' · ') }}</p>
      <p v-if="data.queries?.length">检索词　{{ data.queries.join(' · ') }}</p>
      <p v-if="data.rerank_order?.length">重排顺序（原始名次）　{{ data.rerank_order.map(i => i + 1).join(' → ') }}</p>
      <details v-for="(group, name) in data.groups" :key="name">
        <summary>{{ labels[name] }} · {{ group.chunks.length }} 条片段</summary>
        <ol><li v-for="(chunk, i) in group.chunks" :key="i">{{ chunk.content }}</li></ol>
      </details>
      <details v-if="data.candidates?.length"><summary>重排前全部候选 · {{ data.candidates.length }} 条</summary>
        <ol><li v-for="(chunk, i) in data.candidates" :key="i">{{ chunk.content }}</li></ol>
      </details>
    </template>
  </section>
</template>

<style scoped>
.scroll-note { display: none; }
@media (max-width: 860px) { .scroll-note { display: block; } }
.experiment { min-width: 0; max-width: 100%; overflow-wrap: anywhere; }
.table-scroll { width: 100%; overflow-x: auto; margin: 12px 0; }
table { width: 100%; border-collapse: collapse; font-variant-numeric: tabular-nums; }
th, td { border-bottom: 1px solid var(--line); text-align: right; padding: 10px; white-space: nowrap; }
th:first-child { text-align: left; }
thead { color: var(--text-soft); background: var(--panel-2); }
p { margin: 6px 0; }
summary { color: var(--accent-strong); padding: 7px 0; cursor: pointer; }
ol { max-height: 420px; overflow: auto; padding-left: 24px; }
.changes { max-height: 300px; overflow: auto; }
li { margin: 8px 0; white-space: pre-wrap; }
</style>
