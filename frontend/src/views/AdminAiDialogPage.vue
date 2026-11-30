<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { aiOperation } from '../api/aiOperations'
import { adminError } from '../api/adminResources'
import type { ClarifyResponse } from '../api/travel'
import { dialogFieldLabels } from '../api/travel'

interface Config {
  schema_version: 2
  tone: string
  service_style: string
  optional_topics: string[]
}
interface Snapshot {
  config: Config
  revision: number
  published_revision: number
  published_version: number
}
interface Trial extends ClarifyResponse {
  collected: Record<string, unknown>
  continuation: string
}
const coreRules = Object.entries(dialogFieldLabels).filter(([key]) => key !== 'intent')
const fieldLabel = (field: string) => field === 'city_role' ? '城市是出发地还是目的地' : (dialogFieldLabels[field] ?? field)
const displayFact = (field: string, value: unknown) => field === 'budget_kind' ? (value === 'unlimited' ? '不限' : '已报价')
  : Array.isArray(value) ? value.join('、') : typeof value === 'object' ? JSON.stringify(value) : String(value)
const snapshot = ref<Snapshot>()
const config = ref<Config>()
const busy = ref(false)
const error = ref('')
const notice = ref('')
const input = ref('')
const trial = ref<Trial>()
const exchanges = ref<{ query: string; message: string }[]>([])
const dirty = computed(() => JSON.stringify(config.value) !== JSON.stringify(snapshot.value?.config))

function clearTrial() {
  trial.value = undefined
  exchanges.value = []
  input.value = ''
}
function assign(value: Snapshot) {
  snapshot.value = value
  config.value = JSON.parse(JSON.stringify(value.config))
}
async function run(operation: () => Promise<void>) {
  busy.value = true
  error.value = ''
  notice.value = ''
  try { await operation() }
  catch (cause) { error.value = adminError(cause) }
  finally { busy.value = false }
}
function load() {
  return run(async () => {
    assign(await aiOperation<Snapshot>('/dialog-config'))
    clearTrial()
  })
}
function save() {
  return run(async () => {
    assign(await aiOperation<Snapshot>('/dialog-config/draft', 'PUT', {
      expected_revision: snapshot.value!.revision, config: config.value!,
    }))
    clearTrial()
    notice.value = '草稿已保存。'
  })
}
function publish() {
  return run(async () => {
    assign(await aiOperation<Snapshot>('/dialog-config/publish', 'POST', { expected_revision: snapshot.value!.revision }))
    notice.value = `已发布 v${snapshot.value!.published_version}。`
  })
}
function simulate() {
  const query = input.value.trim()
  if (!query || dirty.value) return
  return run(async () => {
    trial.value = await aiOperation<Trial>('/dialog-config/trial', 'POST', {
      query, expected_revision: snapshot.value!.revision, continuation: trial.value?.continuation,
    })
    exchanges.value.push({ query, message: trial.value.message })
    input.value = ''
  })
}
onMounted(load)
</script>

<template>
  <section class="dialog-page" v-loading="busy">
    <h1>对话配置</h1>
    <el-alert v-if="error" :title="error" type="error" show-icon :closable="false" />
    <el-alert v-if="notice" :title="notice" type="success" show-icon :closable="false" />
    <el-button v-if="!config" @click="load">重新加载</el-button>
    <template v-if="config && snapshot">
      <p>当前发布 v{{ snapshot.published_version }} · 草稿修订 {{ snapshot.revision }}</p>
      <el-form label-position="top">
        <el-form-item label="语气">
          <el-input v-model.trim="config.tone" maxlength="160" />
        </el-form-item>
        <el-form-item label="服务风格">
          <el-input v-model.trim="config.service_style" type="textarea" maxlength="160" />
        </el-form-item>
        <el-form-item label="可选追问主题">
          <div class="dialog-topics">
            <div v-for="(_, index) in config.optional_topics" :key="index" class="dialog-question">
              <el-input v-model.trim="config.optional_topics[index]" :aria-label="`主题 ${index + 1}`" maxlength="160" />
              <el-button @click="config.optional_topics.splice(index, 1)">移除</el-button>
            </div>
            <el-button :disabled="config.optional_topics.length >= 10" @click="config.optional_topics.push('')">添加主题</el-button>
          </div>
        </el-form-item>
        <h2>开始规划所需信息</h2>
        <p>{{ coreRules.map(([, label]) => label).join('、') }}。游客确认这些信息后可主动开始规划。</p>
        <el-button @click="load">重新加载</el-button>
        <el-button :disabled="!dirty" @click="save">保存草稿</el-button>
        <el-button type="primary" :disabled="dirty || snapshot.revision === snapshot.published_revision" @click="publish">发布</el-button>
      </el-form>
      <h2>模拟试聊</h2>
      <p v-if="dirty">保存草稿后可开始试聊。</p>
      <div v-for="(exchange, index) in exchanges" :key="index" class="trial-exchange">
        <p><strong>游客</strong> {{ exchange.query }}</p>
        <p><strong>回复</strong> {{ exchange.message }}</p>
      </div>
      <div v-if="trial">
        <p>缺少信息 · {{ trial.missing_fields.map(fieldLabel).join('、') || '无' }}</p>
        <p v-if="trial.pending.length">待确认 · {{ trial.pending.map(item => fieldLabel(item.field)).join('、') }}</p>
        <p>规划状态 · {{ trial.action === 'ready' ? '已就绪' : '待补充' }}</p>
        <p v-if="trial.planning_summary">{{ trial.planning_summary }}</p>
        <p>已收集字段</p>
        <ul>
          <li v-for="(value, field) in trial.collected" :key="field">{{ fieldLabel(field) }} · {{ displayFact(field, value) }}</li>
        </ul>
      </div>
      <el-form class="dialog-question" @submit.prevent="simulate">
        <el-input v-model="input" placeholder="输入游客需求" aria-label="试聊输入" />
        <el-button native-type="submit" :disabled="dirty || !input.trim()">发送</el-button>
        <el-button @click="clearTrial">清空</el-button>
      </el-form>
    </template>
  </section>
</template>

<style scoped>
.dialog-page { max-width: 860px; }
.dialog-question { display: flex; align-items: center; gap: 8px; width: 100%; }
.dialog-topics { display: grid; gap: 8px; width: 100%; }
.trial-exchange { padding: 4px 12px; margin-bottom: 12px; background: #f3f6fb; white-space: pre-wrap; overflow-wrap: anywhere; }
.el-alert { margin-bottom: 12px; }
</style>

