<script setup>
import { computed } from 'vue'

const props = defineProps({ record: { type: Object, required: true }, evidence: Object })
const status = { applied: '已重排', fallback: '重排失败，已回退', skipped: '跳过重排', unknown: '重排状态待核实' }
const rerank = computed(() => props.record.diagnostics?.rerank || {})
const formatted = value => value == null ? '—' : Number(value).toFixed(3)
const lists = computed(() => [
  ['最终片段', props.record.chunks], ['重排前候选', props.record.candidates]
].filter(([, items]) => Array.isArray(items)))
</script>

<template>
  <section class="evidence">
    <p v-if="Array.isArray(record.queries) && record.queries.length">检索词　{{ record.queries.join(' · ') }}</p>
    <p>
      <strong :class="{ danger: rerank.status === 'fallback' }">{{ status[rerank.status] || status.unknown }}</strong>
      <span v-if="!record.candidates"> · 缺少对照数据</span>
      <span v-if="rerank.error_type"> · {{ rerank.error_type }}</span>
      <span v-if="rerank.ranking_complete === false"> · 未返回的候选按原始顺序补全</span>
    </p>
    <p v-if="Array.isArray(record.rerank_order) && record.rerank_order.length">重排后顺序（原始名次）　{{ record.rerank_order.map(i => i + 1).join(' → ') }}</p>
    <template v-if="evidence?.evidence_groups?.length">
      <p><b>Recall@5</b>　{{ formatted(evidence.before?.recall_at_5) }} → {{ formatted(evidence.recall_at_5) }}
       　<b>MRR@5</b>　{{ formatted(evidence.before?.mrr_at_5) }} → {{ formatted(evidence.mrr_at_5) }}</p>
      <p v-if="evidence.lost_groups?.length" class="danger">重排后丢失第 {{ evidence.lost_groups.join('、') }} 组依据</p>
      <div v-for="(group, i) in evidence.evidence_groups" :key="i" class="group">
        <strong :class="evidence.group_hits?.[i] ? 'success' : 'danger'">
          依据 {{ i + 1 }} · {{ evidence.group_hits?.[i] ? '已找齐' : '未找齐' }}
        </strong>
        <p v-for="(span, j) in group" :key="j">
          {{ span }}　<small v-if="evidence.span_ranks">{{ evidence.span_ranks[i]?.[j] ? '第 ' + evidence.span_ranks[i][j] + ' 条' : '前五条未命中' }}</small>
        </p>
      </div>
    </template>
    <p v-else-if="evidence">边界题，不计入召回率。</p>
    <details v-for="[label, items] in lists" :key="label">
      <summary>{{ label }} · {{ items.length }} 条</summary>
      <ol>
        <li v-for="(chunk, index) in items" :key="index">
          <strong>{{ chunk.title || chunk.document_id || '片段 ' + (index + 1) }}</strong>
          <small>{{ [chunk.source, chunk.version, chunk.chunk_id].filter(Boolean).join(' · ') }}</small>
          <p>{{ chunk.content }}</p>
        </li>
      </ol>
    </details>
  </section>
</template>

<style scoped>
.evidence { margin: 10px 0; overflow-wrap: anywhere; }
.evidence p { white-space: pre-wrap; margin: 4px 0; }
.group { border-left: 3px solid var(--line); padding-left: 12px; margin: 12px 0; }
summary { cursor: pointer; color: var(--accent-strong); padding: 7px 0; }
small { color: var(--muted); font-size: 13px; }
ol { padding-left: 24px; max-height: 440px; overflow: auto; }
li { padding: 8px 0; border-top: 1px solid var(--line); }
li small { display: block; }
</style>
