<script setup>
import { computed, inject, onBeforeUnmount, onMounted, ref, watch } from 'vue'

const props = defineProps({
  api: { type: Object, default: () => ({}) },
  initialTab: { type: String, default: 'tasks' },
  compact: { type: Boolean, default: false },
  showClose: { type: Boolean, default: false },
})
const emit = defineEmits(['action', 'close'])
const hostToast = inject('moviepilot:toast', null)

const loading = ref(false)
const tasksLoading = ref(false)
const saving = ref(false)
const running = ref('')
const testing = ref(false)
const error = ref('')
const activeTab = ref(props.initialTab)
const selectedSiteId = ref('')
const deleteSiteDialog = ref(false)
const closeDialog = ref(false)
const authRule = ref(null)
const authDialog = computed({
  get: () => Boolean(authRule.value),
  set: value => { if (!value) authRule.value = null },
})
const status = ref({ settings: { sites: [] }, sites: [], tasks: [], history: [], downloaders: [], running_jobs: {}, last_runs: {} })
const draft = ref({ sites: [] })
const savedSnapshot = ref('')
const taskSearch = ref('')
const taskFilter = ref('all')
const historySearch = ref('')
const historyFilter = ref('all')
const expandedHistory = ref({})
const openRules = ref([])
const showPassword = ref(false)
let taskRequestId = 0
let pollTimer = null
const refreshTimers = new Set()

const pluginBase = 'plugin/BrushFlowTracker'
const sites = computed(() => draft.value.sites || [])
const selectedSite = computed(() => sites.value.find(site => site.id === selectedSiteId.value) || null)
const selectedIndex = computed(() => sites.value.findIndex(site => site.id === selectedSiteId.value))
const selectedSummary = computed(() => status.value.sites?.find(site => site.id === selectedSiteId.value) || {})
const taskNameOptions = computed(() => selectedSite.value?.rss_rules?.map(rule => rule.name).filter(Boolean) || [])
const dirty = computed(() => Boolean(savedSnapshot.value) && JSON.stringify(draft.value) !== savedSnapshot.value)
const downloaderLabel = computed(() => draft.value.downloader_mode === 'custom'
  ? (draft.value.custom_qb_url || '自定义 qBittorrent')
  : (draft.value.downloader || '尚未选择下载器'))
const downloaderReady = computed(() => draft.value.downloader_mode === 'custom'
  ? Boolean(String(draft.value.custom_qb_url || '').trim())
  : Boolean(draft.value.downloader))

const resolutionOptions = ['8K', '4K', '1080P', '1080I', '720P', '576P', '480P']
const promotionOptions = [
  { title: '不限促销', value: 'any' },
  { title: '仅免费', value: 'free' },
  { title: '免费或双倍上传免费', value: 'free_or_2xfree' },
  { title: '仅双倍上传免费', value: '2xfree' },
]
const promotionShort = { any: '', free: '仅免费', free_or_2xfree: '免费/2xFree', '2xfree': '2xFree' }
const timeUnitOptions = [
  { title: '秒', value: 'seconds' },
  { title: '分钟', value: 'minutes' },
  { title: '小时', value: 'hours' },
  { title: '天', value: 'days' },
]
const sizeUnitOptions = [
  { title: 'KB', value: 'kib' },
  { title: 'MB', value: 'mib' },
  { title: 'GB', value: 'gib' },
  { title: 'TB', value: 'tib' },
]
const unitLabel = Object.fromEntries([...timeUnitOptions, ...sizeUnitOptions].map(option => [option.value, option.title]))
const operationNames = { rss: 'RSS 刷新', free_monitor: '免费期检查', cleanup: '自动删种' }
const taskHeaders = [
  { title: '任务', key: 'name', sortable: false },
  { title: '状态', key: 'state', sortable: true, width: 110 },
  { title: '进度', key: 'progress', sortable: true, width: 150 },
  { title: '分享率', key: 'ratio', sortable: true, width: 110 },
  { title: '速度', key: 'upspeed', sortable: true, width: 130 },
  { title: '免费期', key: 'free_until', sortable: false, width: 130 },
]

// qBittorrent 任务状态 -> 分组、中文名、颜色。
const stateMeta = {
  downloading: ['downloading', '下载中', 'primary'],
  forcedDL: ['downloading', '强制下载', 'primary'],
  metaDL: ['downloading', '获取元数据', 'info'],
  stalledDL: ['downloading', '等待下载', 'warning'],
  queuedDL: ['paused', '排队下载', 'default'],
  allocating: ['downloading', '分配空间', 'info'],
  uploading: ['seeding', '做种中', 'success'],
  forcedUP: ['seeding', '强制做种', 'success'],
  stalledUP: ['seeding', '做种(空闲)', 'success'],
  queuedUP: ['paused', '排队做种', 'default'],
  pausedDL: ['paused', '已暂停', 'default'],
  stoppedDL: ['paused', '已暂停', 'default'],
  pausedUP: ['paused', '已完成', 'default'],
  stoppedUP: ['paused', '已完成', 'default'],
  checkingDL: ['other', '校验中', 'info'],
  checkingUP: ['other', '校验中', 'info'],
  checkingResumeData: ['other', '校验中', 'info'],
  moving: ['other', '移动中', 'info'],
  error: ['error', '错误', 'error'],
  missingFiles: ['error', '文件丢失', 'error'],
  unknown: ['other', '未知', 'default'],
}
function taskState(item) {
  const [group, label, color] = stateMeta[item.state] || ['other', item.state || '未知', 'default']
  return { group, label, color }
}

const tasks = computed(() => status.value.tasks || [])
const taskCounts = computed(() => {
  const counts = { all: tasks.value.length, downloading: 0, seeding: 0, paused: 0, error: 0 }
  for (const task of tasks.value) {
    const group = taskState(task).group
    if (group in counts) counts[group] += 1
  }
  return counts
})
const taskFilters = computed(() => [
  { value: 'all', label: '全部', count: taskCounts.value.all },
  { value: 'downloading', label: '下载中', count: taskCounts.value.downloading },
  { value: 'seeding', label: '做种', count: taskCounts.value.seeding },
  { value: 'paused', label: '暂停/排队', count: taskCounts.value.paused },
  { value: 'error', label: '异常', count: taskCounts.value.error },
])
const filteredTasks = computed(() => {
  const keyword = taskSearch.value.trim().toLowerCase()
  return tasks.value.filter(task => {
    if (taskFilter.value !== 'all' && taskState(task).group !== taskFilter.value) return false
    if (!keyword) return true
    return `${task.name} ${(task.tags || []).join(' ')}`.toLowerCase().includes(keyword)
  })
})
const totalSpeed = computed(() => tasks.value.reduce((sum, task) => ({
  up: sum.up + Number(task.upspeed || 0),
  down: sum.down + Number(task.dlspeed || 0),
}), { up: 0, down: 0 }))

function historyKind(row) {
  if (row.event === 'deleted') return 'deleted'
  if (row.outcome === '排除') return 'excluded'
  if (row.outcome === '失败' || row.outcome === '重试') return 'failed'
  return 'added'
}
const historyRows = computed(() => status.value.history || [])
const historyCounts = computed(() => {
  const counts = { all: historyRows.value.length, added: 0, excluded: 0, deleted: 0, failed: 0 }
  historyRows.value.forEach(row => { counts[historyKind(row)] += 1 })
  return counts
})
const historyFilters = computed(() => [
  { value: 'all', label: '全部', count: historyCounts.value.all },
  { value: 'added', label: '已下载', count: historyCounts.value.added, color: 'success' },
  { value: 'excluded', label: '已排除', count: historyCounts.value.excluded, color: 'error' },
  { value: 'deleted', label: '已删除', count: historyCounts.value.deleted, color: 'warning' },
  { value: 'failed', label: '失败/重试', count: historyCounts.value.failed, color: 'warning' },
])
const filteredHistory = computed(() => {
  const keyword = historySearch.value.trim().toLowerCase()
  return historyRows.value.filter(row => {
    if (historyFilter.value !== 'all' && historyKind(row) !== historyFilter.value) return false
    if (!keyword) return true
    return `${row.title || ''} ${row.reason || ''} ${row.rule_name || ''}`.toLowerCase().includes(keyword)
  })
})

const runningJobs = computed(() => Object.entries(status.value.running_jobs || {}).map(([operation, job]) => ({
  operation, name: operationNames[operation] || operation, seconds: job?.running_seconds || 0,
})))
const lastRuns = computed(() => {
  const runs = status.value.last_runs || {}
  return Object.keys(operationNames).map(operation => {
    const candidates = [runs[`${operation}:${selectedSiteId.value}`], runs[`${operation}:all`]].filter(Boolean)
    candidates.sort((a, b) => String(b.finished_at || '').localeCompare(String(a.finished_at || '')))
    return { operation, name: operationNames[operation], run: candidates[0] || null }
  })
})

function unwrap(response) {
  if (response?.success === false) throw new Error(response.message || '操作失败')
  return response?.data ?? response
}

function notify(message, kind = 'success') {
  if (typeof hostToast?.[kind] === 'function') hostToast[kind](message)
  else if (kind === 'error') error.value = message
}

function uid() {
  return globalThis.crypto?.randomUUID?.().replaceAll('-', '') || `${Date.now()}${Math.random()}`.replace('.', '')
}

function clone(value) {
  return JSON.parse(JSON.stringify(value || {}))
}

function siteColor(index) {
  return ['#7c5cff', '#00897b', '#e07b00', '#0288d1', '#d81b60', '#6d4c41', '#43a047', '#5e35b1'][Math.max(index, 0) % 8]
}

function resetDraft(settings) {
  draft.value = clone(settings || { sites: [] })
  savedSnapshot.value = JSON.stringify(draft.value)
}

async function loadStatus(preserveDraft = false, refreshTasks = true) {
  loading.value = true
  error.value = ''
  try {
    const query = new URLSearchParams({
      include_tasks: 'false',
      include_downloaders: activeTab.value === 'settings' ? 'true' : 'false',
    })
    if (selectedSiteId.value) query.set('site_id', selectedSiteId.value)
    const next = unwrap(await props.api.get(`${pluginBase}/status?${query}`))
    status.value = {
      ...status.value,
      ...next,
      tasks: status.value.tasks || [],
      downloaders: next.downloaders?.length ? next.downloaders : (status.value.downloaders || []),
    }
    if (!preserveDraft) resetDraft(status.value.settings)
    if (!sites.value.some(site => site.id === selectedSiteId.value)) selectedSiteId.value = sites.value[0]?.id || ''
  } catch (err) {
    error.value = err?.message || '加载刷流追新失败'
  } finally {
    loading.value = false
  }
  if (refreshTasks && activeTab.value === 'tasks' && selectedSiteId.value) loadTasks()
}

async function loadTasks(force = false) {
  const siteId = selectedSiteId.value
  if (!siteId) {
    status.value.tasks = []
    return
  }
  const requestId = ++taskRequestId
  tasksLoading.value = true
  try {
    const query = new URLSearchParams({ site_id: siteId, force: force ? 'true' : 'false' })
    const data = unwrap(await props.api.get(`${pluginBase}/tasks?${query}`))
    if (requestId !== taskRequestId || siteId !== selectedSiteId.value) return
    status.value = {
      ...status.value,
      tasks: data.tasks || [],
      sites: data.sites || status.value.sites,
      downloader_error: data.downloader_error || null,
    }
  } catch (err) {
    if (requestId === taskRequestId) status.value.downloader_error = err?.message || '读取 qBittorrent 任务失败'
  } finally {
    if (requestId === taskRequestId) tasksLoading.value = false
  }
}

function refreshPage() {
  loadStatus(true, false)
  if (activeTab.value === 'tasks') loadTasks(true)
}

async function selectSite(siteId) {
  if (!siteId || siteId === selectedSiteId.value) return
  selectedSiteId.value = siteId
  openRules.value = []
  status.value.tasks = []
  await loadStatus(true)
}

function addSite() {
  const id = uid()
  sites.value.push({
    id,
    name: `站点 ${sites.value.length + 1}`,
    enabled: true,
    use_proxy: false,
    user_agent: '',
    uid: '',
    passkey: '',
    rss_rules: [],
    cleanup_rules: [],
  })
  selectedSiteId.value = id
  activeTab.value = 'rss'
}

function confirmDeleteSite() {
  const index = selectedIndex.value
  if (index >= 0) sites.value.splice(index, 1)
  selectedSiteId.value = sites.value[Math.min(index, sites.value.length - 1)]?.id || ''
  deleteSiteDialog.value = false
}

function newRssRule(name) {
  return {
    id: uid(), name, enabled: true, url: '',
    uid: '', passkey: '', rss_key: '', rss_key_name: 'rsskey', cookie: '', user_agent: '', referer: '', use_proxy: null,
    whitelist_keywords: [], blacklist_keywords: [], resolutions: [], promotion: 'any',
    publish_age_from_value: null, publish_age_from_unit: 'minutes',
    publish_age_to_value: null, publish_age_to_unit: 'minutes',
    size_from_value: null, size_from_unit: 'gib',
    size_to_value: null, size_to_unit: 'gib',
  }
}

function uniqueRuleName(base) {
  const names = new Set(taskNameOptions.value)
  if (!names.has(base)) return base
  let index = 2
  while (names.has(`${base} ${index}`)) index += 1
  return `${base} ${index}`
}

function addRssRule() {
  const rules = selectedSite.value.rss_rules
  rules.push(newRssRule(uniqueRuleName(`RSS 任务 ${rules.length + 1}`)))
  openRules.value = [...openRules.value, rules.length - 1]
}

function duplicateRssRule(index) {
  const rules = selectedSite.value.rss_rules
  const copy = { ...clone(rules[index]), id: uid(), name: uniqueRuleName(`${rules[index].name} 副本`) }
  rules.splice(index + 1, 0, copy)
  openRules.value = [index + 1]
}

function openAuthPage(rule) {
  authRule.value = rule
}

function hasAuth(rule) {
  return ['uid', 'passkey', 'rss_key', 'cookie', 'user_agent', 'referer'].some(key => String(rule[key] || '').trim()) || rule.use_proxy !== null
}

function addCleanupRule() {
  selectedSite.value.cleanup_rules.push({
    id: uid(), name: `删种规则 ${selectedSite.value.cleanup_rules.length + 1}`, enabled: true,
    labels: [...taskNameOptions.value], min_seed_hours: 24, min_ratio: 1, delete_files: false,
  })
}

function updateTaskName(task, value) {
  const previous = task.name
  task.name = value
  selectedSite.value.cleanup_rules.forEach(rule => {
    rule.labels = (rule.labels || []).map(label => label === previous ? value : label)
  })
}

function removeRssRule(index) {
  const [removed] = selectedSite.value.rss_rules.splice(index, 1)
  selectedSite.value.cleanup_rules.forEach(rule => {
    rule.labels = (rule.labels || []).filter(label => label !== removed?.name)
  })
  openRules.value = []
}

function removeRule(collection, index) {
  collection.splice(index, 1)
}

function moveRule(collection, index, offset) {
  const target = index + offset
  if (target < 0 || target >= collection.length) return
  const [rule] = collection.splice(index, 1)
  collection.splice(target, 0, rule)
  openRules.value = []
}

function rangeSummary(rule, prefix) {
  const from = rule[`${prefix}_from_value`]
  const to = rule[`${prefix}_to_value`]
  const has = value => value !== null && value !== undefined && value !== ''
  if (!has(from) && !has(to)) return ''
  const text = (value, unit) => has(value) ? `${value}${unitLabel[unit] || ''}` : '不限'
  return `${text(from, rule[`${prefix}_from_unit`])}~${text(to, rule[`${prefix}_to_unit`])}`
}

function ruleSummary(rule) {
  const parts = []
  if (rule.resolutions?.length) parts.push(rule.resolutions.join('/'))
  if (promotionShort[rule.promotion]) parts.push(promotionShort[rule.promotion])
  const age = rangeSummary(rule, 'publish_age')
  if (age) parts.push(`发布 ${age}`)
  const size = rangeSummary(rule, 'size')
  if (size) parts.push(`体积 ${size}`)
  if (rule.whitelist_keywords?.length) parts.push(`包含 ${rule.whitelist_keywords.length} 词`)
  if (rule.blacklist_keywords?.length) parts.push(`排除 ${rule.blacklist_keywords.length} 词`)
  return parts
}

// 保存前在前端给出可定位的错误，避免后端校验报错后用户找不到出错位置。
function validateDraft() {
  for (const site of sites.value) {
    const fail = (message, tab = 'rss') => {
      selectedSiteId.value = site.id
      activeTab.value = tab
      return `站点「${site.name || '未命名'}」：${message}`
    }
    if (!String(site.name || '').trim()) return fail('站点名称不能为空')
    const names = new Set()
    for (const [index, rule] of (site.rss_rules || []).entries()) {
      const name = String(rule.name || '').trim()
      const at = message => { openRules.value = [index]; return fail(`RSS 任务 ${index + 1} ${message}`) }
      if (!name) return at('名称不能为空')
      if (name.includes(',')) return at('名称不能包含英文逗号')
      if (names.has(name)) return at(`名称「${name}」重复，任务名会作为 qB 标签，必须唯一`)
      names.add(name)
      const url = String(rule.url || '').trim()
      if (url && !/^https?:\/\//i.test(url)) return at('RSS 地址必须以 http:// 或 https:// 开头')
    }
  }
  if (draft.value.enabled && !downloaderReady.value) {
    activeTab.value = 'settings'
    return '启用插件前请先选择或填写 qBittorrent 下载器'
  }
  return ''
}

const numericSettings = [
  'dead_seed_wait_minutes', 'dead_seed_min_seeders', 'rss_interval_minutes', 'free_monitor_interval_minutes',
  'cleanup_interval_minutes', 'request_timeout_seconds', 'history_limit', 'custom_qb_port',
  'reannounce_window_minutes', 'rss_parallel', 'best_version_wait_minutes',
]

async function saveSettings() {
  if (saving.value) return
  const problem = validateDraft()
  if (problem) {
    notify(problem, 'error')
    return
  }
  saving.value = true
  try {
    const payload = clone(draft.value)
    numericSettings.forEach(key => { if (payload[key] === '' || payload[key] === null) delete payload[key] })
    const rangeFields = ['publish_age_from_value', 'publish_age_to_value', 'size_from_value', 'size_to_value']
    payload.sites.forEach(site => {
      site.rss_rules.forEach(rule => {
        rangeFields.forEach(key => { if (rule[key] === '') rule[key] = null })
      })
      site.cleanup_rules.forEach(rule => {
        if (rule.min_seed_hours === '' || rule.min_seed_hours === null) rule.min_seed_hours = 0
        if (rule.min_ratio === '' || rule.min_ratio === null) rule.min_ratio = 0
      })
    })
    const data = unwrap(await props.api.post(`${pluginBase}/settings`, payload))
    status.value = {
      ...status.value,
      ...data,
      tasks: status.value.tasks || [],
      downloaders: status.value.downloaders || [],
    }
    resetDraft(status.value.settings)
    notify('配置已保存，定时任务已更新')
    emit('action')
  } catch (err) {
    notify(err?.message || '保存配置失败', 'error')
  } finally {
    saving.value = false
  }
}

function discardChanges() {
  draft.value = JSON.parse(savedSnapshot.value || '{"sites":[]}')
  if (!sites.value.some(site => site.id === selectedSiteId.value)) selectedSiteId.value = sites.value[0]?.id || ''
}

async function runOperation(operation) {
  if (dirty.value) notify('提示：后台任务使用已保存的配置，当前修改尚未保存', 'warning')
  running.value = operation
  try {
    unwrap(await props.api.post(`${pluginBase}/run`, { operation, site_id: selectedSiteId.value || null }))
    notify(`${operationNames[operation]}已提交到后台`)
    scheduleStatusRefresh()
  } catch (err) {
    notify(err?.message || '提交任务失败', 'error')
  } finally {
    running.value = ''
  }
}

function scheduleStatusRefresh() {
  for (const delay of [2000, 6000, 15000]) {
    const timer = globalThis.setTimeout(() => {
      refreshTimers.delete(timer)
      loadStatus(true, false)
      if (activeTab.value === 'tasks') loadTasks(true)
    }, delay)
    refreshTimers.add(timer)
  }
}

async function testDownloader() {
  testing.value = true
  try {
    const data = unwrap(await props.api.post(`${pluginBase}/test-downloader`, {
      downloader: draft.value.downloader || '',
      downloader_mode: draft.value.downloader_mode || 'moviepilot',
      custom_qb_url: draft.value.custom_qb_url || '',
      custom_qb_host: draft.value.custom_qb_host || '',
      custom_qb_port: Number(draft.value.custom_qb_port || 8080),
      custom_qb_username: draft.value.custom_qb_username || '',
      custom_qb_password: draft.value.custom_qb_password || '',
      custom_qb_save_path: draft.value.custom_qb_save_path || '',
    }))
    notify(`连接正常，当前共 ${data.torrent_count} 个任务`)
  } catch (err) {
    notify(err?.message || 'qBittorrent 连接失败', 'error')
  } finally {
    testing.value = false
  }
}

function requestClose() {
  if (dirty.value) closeDialog.value = true
  else emit('close')
}

function discardAndClose() {
  closeDialog.value = false
  discardChanges()
  emit('close')
}

async function saveAndClose() {
  await saveSettings()
  if (dirty.value) return
  closeDialog.value = false
  emit('close')
}

function formatBytes(value) {
  const bytes = Number(value || 0)
  if (!bytes) return '0 B'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  const index = Math.min(Math.floor(Math.log(bytes) / Math.log(1024)), units.length - 1)
  return `${(bytes / 1024 ** index).toFixed(index > 1 ? 1 : 0)} ${units[index]}`
}

function historyMeta(row) {
  const parts = []
  if (row.reason) parts.push(row.reason)
  else parts.push(row.rule_name || 'RSS 任务', row.resolution || '未知画质')
  if (Number(row.size || 0) > 0) parts.push(formatBytes(row.size))
  return parts.join(' · ')
}

const historyStyle = {
  added: { icon: 'mdi-download-circle-outline', color: 'success', label: '下载' },
  excluded: { icon: 'mdi-close-circle-outline', color: 'error', label: '排除' },
  deleted: { icon: 'mdi-delete-circle-outline', color: 'warning', label: '删除' },
  failed: { icon: 'mdi-alert-circle-outline', color: 'warning', label: '失败' },
}
function historyLook(row) {
  const look = historyStyle[historyKind(row)]
  return row.outcome === '重试' ? { ...look, label: '重试' } : look
}
function historyKey(row, index) {
  return `${row.time}-${index}`
}

function formatTime(value) {
  if (!value) return '-'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString('zh-CN', { hour12: false })
}

function formatRelative(value) {
  if (!value) return '从未'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return String(value)
  const seconds = Math.round((Date.now() - date.getTime()) / 1000)
  if (seconds < 60) return '刚刚'
  if (seconds < 3600) return `${Math.floor(seconds / 60)} 分钟前`
  if (seconds < 86400) return `${Math.floor(seconds / 3600)} 小时前`
  return `${Math.floor(seconds / 86400)} 天前`
}

function formatDuration(seconds) {
  const total = Number(seconds || 0)
  const hours = Math.floor(total / 3600)
  if (hours >= 24) return `${Math.floor(hours / 24)} 天 ${hours % 24} 小时`
  if (hours >= 1) return `${hours} 小时`
  return `${Math.floor(total / 60)} 分钟`
}

function freeLeft(value) {
  if (!value) return null
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return { text: String(value), color: '' }
  const minutes = Math.round((date.getTime() - Date.now()) / 60000)
  if (minutes <= 0) return { text: '已到期', color: 'text-error' }
  const text = minutes >= 1440
    ? `剩 ${Math.floor(minutes / 1440)} 天 ${Math.floor((minutes % 1440) / 60)} 时`
    : minutes >= 60 ? `剩 ${Math.floor(minutes / 60)} 时 ${minutes % 60} 分` : `剩 ${minutes} 分钟`
  return { text, color: minutes < 60 ? 'text-warning' : 'text-success' }
}

function runResultText(run) {
  if (!run) return '尚未运行'
  if (run.error) return `失败：${run.error}`
  const result = run.result || {}
  if (result.skipped) return '上一轮仍在运行，已跳过'
  const labels = {
    fetched: '读取', matched: '命中', added: '添加', deleted: '删除', expired: '到期', protected: '保护',
    replaced: '替换', replacement_deleted: '清理旧版', dead_seed_deleted: '死种',
    waiting: '等待更优', reannounced: '重新汇报',
  }
  const parts = Object.entries(labels).filter(([key]) => Number(result[key] || 0) > 0).map(([key, label]) => `${label} ${result[key]}`)
  return parts.length ? parts.join(' · ') : '无变化'
}

function onKeydown(event) {
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 's') {
    event.preventDefault()
    if (dirty.value) saveSettings()
  }
}

function onBeforeUnload(event) {
  if (!dirty.value) return
  event.preventDefault()
  event.returnValue = ''
}

function startPolling() {
  stopPolling()
  pollTimer = globalThis.setInterval(() => {
    if (globalThis.document?.hidden || activeTab.value !== 'tasks' || tasksLoading.value) return
    loadTasks()
    if (runningJobs.value.length) loadStatus(true, false)
  }, 20000)
}

function stopPolling() {
  if (pollTimer) globalThis.clearInterval(pollTimer)
  pollTimer = null
}

watch(() => props.initialTab, value => { if (value) activeTab.value = value })
watch(activeTab, value => {
  if (value === 'tasks') loadTasks()
  if (value === 'settings' && !status.value.downloaders?.length) loadStatus(true, false)
})
onMounted(() => {
  loadStatus()
  startPolling()
  globalThis.addEventListener?.('keydown', onKeydown)
  globalThis.addEventListener?.('beforeunload', onBeforeUnload)
})
onBeforeUnmount(() => {
  stopPolling()
  refreshTimers.forEach(timer => globalThis.clearTimeout(timer))
  refreshTimers.clear()
  globalThis.removeEventListener?.('keydown', onKeydown)
  globalThis.removeEventListener?.('beforeunload', onBeforeUnload)
})
</script>

<template>
  <div class="tracker" :class="{ 'tracker--compact': compact }">
    <header class="tracker__header">
      <div class="tracker__identity">
        <div class="brand-mark"><VIcon icon="mdi-rss-box" size="26" /></div>
        <div class="brand-text">
          <h1>刷流追新 <span class="state-dot" :class="draft.enabled ? 'state-dot--on' : ''" />
            <small>{{ draft.enabled ? '运行中' : '已停用' }}</small>
          </h1>
          <p>
            <VIcon icon="mdi-server-network" size="14" />{{ downloaderLabel }}
            <template v-for="job in runningJobs" :key="job.operation">
              <span class="job-pill"><VProgressCircular indeterminate size="10" width="2" />{{ job.name }} {{ job.seconds }}s</span>
            </template>
          </p>
        </div>
      </div>
      <div class="tracker__actions">
        <transition name="fade">
          <div v-if="dirty" class="dirty-hint">
            <VIcon icon="mdi-circle-medium" color="warning" />未保存
            <VBtn class="dirty-undo" size="small" variant="text" @click="discardChanges">撤销</VBtn>
          </div>
        </transition>
        <VTooltip text="刷新数据" location="bottom"><template #activator="{ props: tip }"><VBtn v-bind="tip" icon="mdi-refresh" variant="text" :loading="loading || tasksLoading" @click="refreshPage" /></template></VTooltip>
        <VTooltip text="保存 (Ctrl+S)" location="bottom">
          <template #activator="{ props: tip }">
            <VBtn v-bind="tip" :color="dirty ? 'primary' : undefined" :variant="dirty ? 'flat' : 'tonal'" prepend-icon="mdi-content-save" :loading="saving" @click="saveSettings">保存</VBtn>
          </template>
        </VTooltip>
        <VTooltip v-if="showClose" text="关闭" location="bottom"><template #activator="{ props: tip }"><VBtn v-bind="tip" icon="mdi-close" variant="text" @click="requestClose" /></template></VTooltip>
      </div>
    </header>

    <VAlert v-if="error" type="error" variant="tonal" density="compact" closable @click:close="error = ''">{{ error }}</VAlert>
    <VAlert v-if="!loading && !downloaderReady && sites.length" type="info" variant="tonal" density="compact">
      尚未配置 qBittorrent 下载器。
      <a href="#" class="inline-link" @click.prevent="activeTab = 'settings'">前往全局设置</a>
    </VAlert>

    <div v-if="loading && !sites.length && !savedSnapshot" class="tracker__loading"><VSkeletonLoader type="list-item-three-line, article" /></div>
    <div v-else class="tracker__layout">
      <aside class="site-rail surface">
        <div class="site-rail__head">
          <strong>站点 <span class="muted">{{ sites.length }}</span></strong>
          <VTooltip text="新增站点"><template #activator="{ props: tip }"><VBtn v-bind="tip" icon="mdi-plus" size="small" variant="tonal" color="primary" @click="addSite" /></template></VTooltip>
        </div>
        <div class="site-list">
          <button
            v-for="(site, index) in sites" :key="site.id" type="button" class="site-item"
            :class="{ 'site-item--active': site.id === selectedSiteId, 'site-item--off': !site.enabled }"
            :style="{ '--site-color': siteColor(index) }" @click="selectSite(site.id)"
          >
            <span class="site-item__avatar">{{ (site.name || '?').slice(0, 1).toUpperCase() }}</span>
            <span class="site-item__body">
              <strong>{{ site.name || '未命名站点' }}</strong>
              <small>{{ site.rss_rules.length }} RSS · {{ site.cleanup_rules.length }} 删种<template v-if="!site.enabled"> · 已停用</template></small>
            </span>
            <span v-if="status.sites?.find(row => row.id === site.id)?.managed_count" class="site-item__count">
              {{ status.sites.find(row => row.id === site.id).managed_count }}
            </span>
          </button>
          <div v-if="!sites.length" class="muted rail-empty">暂无站点</div>
        </div>
      </aside>

      <main class="workspace">
        <div class="mobile-site">
          <VSelect :model-value="selectedSiteId" :items="sites" item-title="name" item-value="id" label="当前站点" density="compact" hide-details @update:model-value="selectSite" />
          <VBtn icon="mdi-plus" variant="tonal" color="primary" @click="addSite" />
        </div>

        <template v-if="selectedSite">
          <div class="site-head surface" :style="{ '--site-color': siteColor(selectedIndex) }">
            <div class="site-head__name">
              <span class="site-item__avatar site-item__avatar--lg">{{ (selectedSite.name || '?').slice(0, 1).toUpperCase() }}</span>
              <VTextField
                v-model="selectedSite.name" class="site-name-field" label="站点名称" variant="outlined" density="compact"
                :rules="[value => Boolean(String(value || '').trim()) || '站点名称不能为空']" hide-details="auto"
              />
            </div>
            <div class="site-head__actions">
              <VSwitch v-model="selectedSite.enabled" :label="selectedSite.enabled ? '已启用' : '已停用'" hide-details color="success" inset density="compact" />
              <VTooltip text="删除站点"><template #activator="{ props: tip }"><VBtn v-bind="tip" icon="mdi-delete-outline" color="error" variant="text" @click="deleteSiteDialog = true" /></template></VTooltip>
            </div>
          </div>

          <VTabs v-model="activeTab" class="tracker-tabs" color="primary" show-arrows density="comfortable">
            <VTab value="tasks" prepend-icon="mdi-download-network-outline">任务<span v-if="tasks.length" class="tab-count">{{ tasks.length }}</span></VTab>
            <VTab value="rss" prepend-icon="mdi-rss">RSS 任务<span class="tab-count">{{ selectedSite.rss_rules.length }}</span></VTab>
            <VTab value="cleanup" prepend-icon="mdi-broom">删种规则<span class="tab-count">{{ selectedSite.cleanup_rules.length }}</span></VTab>
            <VTab value="history" prepend-icon="mdi-history">记录</VTab>
            <VTab value="settings" prepend-icon="mdi-tune-variant">设置</VTab>
          </VTabs>

          <VWindow v-model="activeTab" class="tracker-window">
            <!-- 任务 -->
            <VWindowItem value="tasks">
              <div class="stats">
                <div class="stat surface"><VIcon icon="mdi-download-circle-outline" color="primary" class="stat__icon" /><span>托管任务</span><strong>{{ selectedSummary.managed_count || 0 }}</strong><small>下载中 {{ taskCounts.downloading }} · 做种 {{ taskCounts.seeding }}</small></div>
                <div class="stat surface"><VIcon icon="mdi-swap-vertical-bold" color="success" class="stat__icon" /><span>实时速度</span><strong class="stat__speed">↑ {{ formatBytes(totalSpeed.up) }}/s</strong><small>↓ {{ formatBytes(totalSpeed.down) }}/s</small></div>
                <div class="stat surface"><VIcon icon="mdi-text-box-search-outline" color="info" class="stat__icon" /><span>上轮 RSS</span><strong>{{ selectedSummary.stats?.added || 0 }}<em> / {{ selectedSummary.stats?.matched || 0 }} / {{ selectedSummary.stats?.fetched || 0 }}</em></strong><small>添加 / 命中 / 读取</small></div>
                <div class="stat surface"><VIcon icon="mdi-clock-outline" color="warning" class="stat__icon" /><span>上次刷新</span><strong>{{ formatRelative(selectedSummary.stats?.last_rss_at) }}</strong><small>每 {{ draft.rss_interval_minutes || 10 }} 分钟自动刷新</small></div>
              </div>

              <div class="run-strip">
                <div v-for="entry in lastRuns" :key="entry.operation" class="run-card surface" :class="{ 'run-card--error': entry.run?.error }">
                  <div class="run-card__head">
                    <strong>{{ entry.name }}</strong>
                    <span class="muted">{{ entry.run ? formatRelative(entry.run.finished_at) : '' }}</span>
                  </div>
                  <span class="run-card__result" :title="runResultText(entry.run)">{{ runResultText(entry.run) }}</span>
                  <VBtn size="small" variant="tonal" :color="entry.run?.error ? 'error' : 'primary'" :loading="running === entry.operation" :disabled="Boolean(running) || runningJobs.some(job => job.operation === entry.operation)" @click="runOperation(entry.operation)">
                    {{ runningJobs.some(job => job.operation === entry.operation) ? '运行中' : '立即执行' }}
                  </VBtn>
                </div>
              </div>

              <VAlert v-if="status.downloader_error" type="warning" variant="tonal" density="compact" class="mb-3">{{ status.downloader_error }}</VAlert>

              <section class="panel surface">
                <header class="panel__head">
                  <div><h2>托管任务</h2><p>仅显示本插件添加到 qBittorrent 的任务，每 20 秒自动刷新</p></div>
                  <VTextField v-model="taskSearch" class="search-field" density="compact" variant="outlined" placeholder="搜索名称或标签" prepend-inner-icon="mdi-magnify" clearable hide-details />
                </header>
                <div class="filter-chips">
                  <VChip v-for="filter in taskFilters" :key="filter.value" size="small" :variant="taskFilter === filter.value ? 'flat' : 'tonal'" :color="taskFilter === filter.value ? 'primary' : undefined" @click="taskFilter = filter.value">
                    {{ filter.label }}<span class="chip-count">{{ filter.count }}</span>
                  </VChip>
                </div>
                <VDataTable :headers="taskHeaders" :items="filteredTasks" :loading="tasksLoading" density="comfortable" class="task-table" items-per-page="25" items-per-page-text="每页" page-text="{0}-{1} / 共 {2}" :hide-default-footer="filteredTasks.length <= 25" hover>
                  <template #item.name="{ item }">
                    <div class="task-name">
                      <strong :title="item.name">{{ item.name }}</strong>
                      <small>{{ formatBytes(item.size) }}<template v-for="tag in item.tags || []" :key="tag"> · <span class="tag">{{ tag }}</span></template></small>
                    </div>
                  </template>
                  <template #item.state="{ item }"><VChip size="x-small" variant="tonal" :color="taskState(item).color" label>{{ taskState(item).label }}</VChip></template>
                  <template #item.progress="{ item }">
                    <div class="progress-cell">
                      <VProgressLinear :model-value="item.progress" height="6" rounded :color="item.progress >= 100 ? 'success' : 'primary'" />
                      <span>{{ item.progress }}%</span>
                    </div>
                  </template>
                  <template #item.ratio="{ item }"><strong>{{ Number(item.ratio || 0).toFixed(2) }}</strong><small class="block-muted">{{ formatDuration(item.seeding_time) }}</small></template>
                  <template #item.upspeed="{ item }"><span class="text-success">↑ {{ formatBytes(item.upspeed) }}/s</span><small class="block-muted">↓ {{ formatBytes(item.dlspeed) }}/s</small></template>
                  <template #item.free_until="{ item }">
                    <template v-if="freeLeft(item.free_until)"><span :class="freeLeft(item.free_until).color" :title="formatTime(item.free_until)">{{ freeLeft(item.free_until).text }}</span></template>
                    <span v-else class="muted">-</span>
                  </template>
                  <template #no-data>
                    <div class="empty-table">
                      <VIcon icon="mdi-tray-remove" size="36" />
                      <span>{{ tasks.length ? '没有符合筛选条件的任务' : '当前站点没有托管任务' }}</span>
                    </div>
                  </template>
                </VDataTable>
                <div class="task-cards">
                  <article v-for="item in filteredTasks" :key="item.hash" class="task-card">
                    <div class="task-card__head">
                      <strong>{{ item.name }}</strong>
                      <VChip size="x-small" variant="tonal" :color="taskState(item).color" label>{{ taskState(item).label }}</VChip>
                    </div>
                    <div class="progress-cell">
                      <VProgressLinear :model-value="item.progress" height="6" rounded :color="item.progress >= 100 ? 'success' : 'primary'" />
                      <span>{{ item.progress }}%</span>
                    </div>
                    <div class="task-card__meta">
                      <span>{{ formatBytes(item.size) }}</span>
                      <span>分享率 {{ Number(item.ratio || 0).toFixed(2) }}</span>
                      <span class="text-success">↑ {{ formatBytes(item.upspeed) }}/s</span>
                      <span>↓ {{ formatBytes(item.dlspeed) }}/s</span>
                      <span v-if="freeLeft(item.free_until)" :class="freeLeft(item.free_until).color">{{ freeLeft(item.free_until).text }}</span>
                    </div>
                  </article>
                  <div v-if="!filteredTasks.length" class="empty-table">
                    <VIcon icon="mdi-tray-remove" size="36" />
                    <span>{{ tasks.length ? '没有符合筛选条件的任务' : '当前站点没有托管任务' }}</span>
                  </div>
                </div>
              </section>
            </VWindowItem>

            <!-- RSS -->
            <VWindowItem value="rss">
              <section class="panel surface">
                <header class="panel__head">
                  <div><h2>RSS 选种任务</h2><p>任务名会作为 qBittorrent 标签；所有条件需同时满足才会下载</p></div>
                  <VBtn color="primary" variant="flat" prepend-icon="mdi-plus" @click="addRssRule">新增任务</VBtn>
                </header>
                <div v-if="!selectedSite.rss_rules.length" class="empty-state">
                  <VIcon icon="mdi-rss-off" size="48" />
                  <strong>尚未配置 RSS 任务</strong>
                  <span>添加一个 RSS 订阅地址，插件会按规则自动选种下载</span>
                  <VBtn color="primary" variant="tonal" prepend-icon="mdi-plus" @click="addRssRule">新增任务</VBtn>
                </div>
                <VExpansionPanels v-else v-model="openRules" multiple variant="accordion" class="rule-list">
                  <VExpansionPanel v-for="(rule, index) in selectedSite.rss_rules" :key="rule.id" :class="{ 'rule--off': !rule.enabled }">
                    <VExpansionPanelTitle>
                      <div class="rule-title">
                        <VSwitch v-model="rule.enabled" color="success" inset density="compact" hide-details class="rule-title__switch" @click.stop />
                        <div class="rule-title__text">
                          <strong>{{ rule.name || `RSS 任务 ${index + 1}` }}</strong>
                          <div class="rule-title__meta">
                            <span v-if="!rule.url" class="text-warning"><VIcon icon="mdi-alert-outline" size="14" />未填写 RSS 地址</span>
                            <span v-for="part in ruleSummary(rule)" :key="part" class="meta-chip">{{ part }}</span>
                            <span v-if="rule.url && !ruleSummary(rule).length" class="muted">不限条件</span>
                            <span v-if="hasAuth(rule)" class="meta-chip meta-chip--auth"><VIcon icon="mdi-shield-key-outline" size="12" />独立认证</span>
                          </div>
                        </div>
                      </div>
                    </VExpansionPanelTitle>
                    <VExpansionPanelText>
                      <div class="form-section">
                        <div class="form-section__label">基本信息</div>
                        <div class="rule-grid">
                          <VTextField
                            :model-value="rule.name" label="任务名称（同时作为 qB 标签）" density="comfortable"
                            :rules="[value => Boolean(String(value || '').trim()) || '任务名称不能为空', value => !String(value || '').includes(',') || '不能包含英文逗号']"
                            hide-details="auto" @update:model-value="updateTaskName(rule, $event)"
                          />
                          <VSelect v-model="rule.promotion" :items="promotionOptions" label="促销筛选" density="comfortable" hide-details />
                          <VTextField
                            v-model="rule.url" class="span-2" label="RSS 订阅地址" density="comfortable" prepend-inner-icon="mdi-link-variant"
                            placeholder="https://tracker.example/torrentrss.php?..." hide-details="auto"
                            :rules="[value => !value || /^https?:\/\//i.test(String(value).trim()) || '必须以 http:// 或 https:// 开头']"
                          />
                        </div>
                      </div>
                      <div class="form-section">
                        <div class="form-section__label">关键词与画质</div>
                        <div class="rule-grid">
                          <VCombobox v-model="rule.whitelist_keywords" label="白名单（必须全部包含）" density="comfortable" multiple chips closable-chips hide-details placeholder="输入后回车" />
                          <VCombobox v-model="rule.blacklist_keywords" label="黑名单（命中任一即排除）" density="comfortable" multiple chips closable-chips hide-details placeholder="输入后回车" />
                          <VSelect v-model="rule.resolutions" class="span-2" :items="resolutionOptions" label="分辨率（留空为不限，并参与最佳版本去重）" density="comfortable" multiple chips closable-chips clearable hide-details />
                        </div>
                      </div>
                      <div class="form-section">
                        <div class="form-section__label">范围限制<span class="muted">（留空表示不限）</span></div>
                        <div class="rule-grid">
                          <div class="range-control">
                            <span>发种时间（距今）</span>
                            <div class="range-fields">
                              <div class="value-unit"><VTextField v-model.number="rule.publish_age_from_value" type="number" min="0" label="从" density="compact" clearable hide-details /><VSelect v-model="rule.publish_age_from_unit" :items="timeUnitOptions" density="compact" aria-label="起始时间单位" hide-details /></div>
                              <b>~</b>
                              <div class="value-unit"><VTextField v-model.number="rule.publish_age_to_value" type="number" min="0" label="到" density="compact" clearable hide-details /><VSelect v-model="rule.publish_age_to_unit" :items="timeUnitOptions" density="compact" aria-label="结束时间单位" hide-details /></div>
                            </div>
                          </div>
                          <div class="range-control">
                            <span>种子体积</span>
                            <div class="range-fields">
                              <div class="value-unit"><VTextField v-model.number="rule.size_from_value" type="number" min="0" step="0.1" label="从" density="compact" clearable hide-details /><VSelect v-model="rule.size_from_unit" :items="sizeUnitOptions" density="compact" aria-label="起始体积单位" hide-details /></div>
                              <b>~</b>
                              <div class="value-unit"><VTextField v-model.number="rule.size_to_value" type="number" min="0" step="0.1" label="到" density="compact" clearable hide-details /><VSelect v-model="rule.size_to_unit" :items="sizeUnitOptions" density="compact" aria-label="结束体积单位" hide-details /></div>
                            </div>
                          </div>
                        </div>
                      </div>
                      <div class="rule-actions">
                        <VBtn icon="mdi-arrow-up" size="small" variant="text" :disabled="index === 0" aria-label="上移" @click="moveRule(selectedSite.rss_rules, index, -1)" />
                        <VBtn icon="mdi-arrow-down" size="small" variant="text" :disabled="index === selectedSite.rss_rules.length - 1" aria-label="下移" @click="moveRule(selectedSite.rss_rules, index, 1)" />
                        <VBtn size="small" variant="text" prepend-icon="mdi-content-copy" @click="duplicateRssRule(index)">复制</VBtn>
                        <VSpacer />
                        <VBtn size="small" variant="tonal" :color="hasAuth(rule) ? 'success' : 'primary'" prepend-icon="mdi-shield-key-outline" @click="openAuthPage(rule)">认证 / 防 403</VBtn>
                        <VBtn size="small" color="error" variant="text" prepend-icon="mdi-delete-outline" @click="removeRssRule(index)">删除</VBtn>
                      </div>
                    </VExpansionPanelText>
                  </VExpansionPanel>
                </VExpansionPanels>
              </section>
            </VWindowItem>

            <!-- 删种 -->
            <VWindowItem value="cleanup">
              <section class="panel surface">
                <header class="panel__head">
                  <div><h2>顺序删种规则</h2><p>从上到下匹配，每个任务只执行第一条命中的规则；尚无完整副本的资源会被保护</p></div>
                  <VBtn color="primary" variant="flat" prepend-icon="mdi-plus" @click="addCleanupRule">新增规则</VBtn>
                </header>
                <div v-if="!selectedSite.cleanup_rules.length" class="empty-state">
                  <VIcon icon="mdi-broom" size="48" />
                  <strong>尚未配置自动删种</strong>
                  <span>按做种时长和分享率自动清理已完成的刷流任务</span>
                  <VBtn color="primary" variant="tonal" prepend-icon="mdi-plus" @click="addCleanupRule">新增规则</VBtn>
                </div>
                <div v-else class="cleanup-list">
                  <div v-for="(rule, index) in selectedSite.cleanup_rules" :key="rule.id" class="cleanup-rule" :class="{ 'rule--off': !rule.enabled }">
                    <div class="order">{{ index + 1 }}</div>
                    <div class="cleanup-body">
                      <div class="cleanup-fields">
                        <VTextField v-model="rule.name" label="规则名称" density="compact" hide-details />
                        <VSelect v-model="rule.labels" :items="taskNameOptions" label="适用任务（任一匹配）" density="compact" multiple chips closable-chips hide-details />
                        <VTextField v-model.number="rule.min_seed_hours" type="number" min="0" step="0.5" label="做种时长 ≥" suffix="小时" density="compact" hide-details />
                        <VTextField v-model.number="rule.min_ratio" type="number" min="0" step="0.1" label="分享率 ≥" density="compact" hide-details />
                      </div>
                      <div class="cleanup-foot">
                        <span class="muted">做种满 <b>{{ rule.min_seed_hours || 0 }}</b> 小时且分享率达到 <b>{{ rule.min_ratio || 0 }}</b> 时删除任务{{ rule.delete_files ? '和文件' : '（保留文件）' }}</span>
                        <VSpacer />
                        <VSwitch v-model="rule.delete_files" label="删除文件" hide-details color="error" inset density="compact" />
                        <VSwitch v-model="rule.enabled" label="启用" hide-details color="success" inset density="compact" />
                      </div>
                    </div>
                    <div class="vertical-actions">
                      <VBtn icon="mdi-arrow-up" size="small" variant="text" :disabled="index === 0" aria-label="上移" @click="moveRule(selectedSite.cleanup_rules, index, -1)" />
                      <VBtn icon="mdi-arrow-down" size="small" variant="text" :disabled="index === selectedSite.cleanup_rules.length - 1" aria-label="下移" @click="moveRule(selectedSite.cleanup_rules, index, 1)" />
                      <VBtn icon="mdi-delete-outline" size="small" color="error" variant="text" aria-label="删除" @click="removeRule(selectedSite.cleanup_rules, index)" />
                    </div>
                  </div>
                </div>
              </section>
            </VWindowItem>

            <!-- 记录 -->
            <VWindowItem value="history">
              <section class="panel surface">
                <header class="panel__head">
                  <div><h2>处理记录</h2><p>最近 100 条；展开可对比规则条件与实际检测值，点击名称打开种子页面</p></div>
                  <VTextField v-model="historySearch" class="search-field" density="compact" variant="outlined" placeholder="搜索名称或原因" prepend-inner-icon="mdi-magnify" clearable hide-details />
                </header>
                <div class="filter-chips">
                  <VChip v-for="filter in historyFilters" :key="filter.value" size="small" :variant="historyFilter === filter.value ? 'flat' : 'tonal'" :color="historyFilter === filter.value ? (filter.color || 'primary') : undefined" @click="historyFilter = filter.value">
                    {{ filter.label }}<span class="chip-count">{{ filter.count }}</span>
                  </VChip>
                </div>
                <div class="history-list">
                  <article v-for="(row, index) in filteredHistory" :key="historyKey(row, index)">
                    <VIcon :icon="historyLook(row).icon" :color="historyLook(row).color" />
                    <div class="history-body">
                      <div class="history-title">
                        <VChip size="x-small" label variant="tonal" :color="historyLook(row).color">{{ historyLook(row).label }}</VChip>
                        <a v-if="row.link" :href="row.link" target="_blank" rel="noopener noreferrer">{{ row.title }}</a>
                        <strong v-else>{{ row.title }}</strong>
                      </div>
                      <span class="history-result">{{ historyMeta(row) }}</span>
                      <template v-if="row.rule_summary || row.actual_summary">
                        <button type="button" class="link-btn" @click="expandedHistory[historyKey(row, index)] = !expandedHistory[historyKey(row, index)]">
                          {{ expandedHistory[historyKey(row, index)] ? '收起详情' : '查看详情' }}
                        </button>
                        <div v-if="expandedHistory[historyKey(row, index)]" class="history-detail">
                          <span v-if="row.rule_summary"><b>规则条件</b>{{ row.rule_summary }}</span>
                          <span v-if="row.actual_summary"><b>实际检测</b>{{ row.actual_summary }}</span>
                        </div>
                      </template>
                    </div>
                    <time :title="formatTime(row.time)">{{ formatRelative(row.time) }}</time>
                  </article>
                  <div v-if="!filteredHistory.length" class="empty-table">
                    <VIcon icon="mdi-history" size="36" />
                    <span>{{ historyRows.length ? '没有符合筛选条件的记录' : '暂无处理记录' }}</span>
                  </div>
                </div>
              </section>
            </VWindowItem>

            <!-- 设置 -->
            <VWindowItem value="settings">
              <div class="settings-stack">
                <section class="panel surface">
                  <header class="panel__head"><div><h2><VIcon icon="mdi-power" size="20" />插件</h2><p>全局开关，对所有站点生效</p></div></header>
                  <div class="settings-grid">
                    <VSwitch v-model="draft.enabled" label="启用插件（注册定时任务）" color="success" hide-details inset />
                    <VSwitch v-model="draft.show_sidebar_nav" label="在侧栏显示入口" color="primary" hide-details inset />
                  </div>
                </section>

                <section class="panel surface">
                  <header class="panel__head">
                    <div><h2><VIcon icon="mdi-server-network" size="20" />qBittorrent 连接</h2><p>所有站点共用这一个下载器</p></div>
                    <VBtn variant="tonal" prepend-icon="mdi-connection" :loading="testing" :disabled="!downloaderReady" @click="testDownloader">测试连接</VBtn>
                  </header>
                  <VBtnToggle v-model="draft.downloader_mode" mandatory color="primary" variant="outlined" density="comfortable" class="mode-toggle">
                    <VBtn value="moviepilot" prepend-icon="mdi-movie-open-outline">MoviePilot 下载器</VBtn>
                    <VBtn value="custom" prepend-icon="mdi-cog-outline">自定义连接</VBtn>
                  </VBtnToggle>
                  <div class="settings-grid">
                    <VSelect
                      v-if="draft.downloader_mode !== 'custom'" v-model="draft.downloader" class="span-2" :items="status.downloaders"
                      label="选择 qBittorrent 下载器" placeholder="在 MoviePilot「设定 → 下载器」中添加" :loading="loading" no-data-text="未找到已启用的 qBittorrent 下载器" hide-details
                    />
                    <template v-else>
                      <VTextField v-model="draft.custom_qb_url" class="span-2" label="WebUI 地址" placeholder="http://127.0.0.1:8080" prepend-inner-icon="mdi-web" hide-details />
                      <VTextField v-model="draft.custom_qb_username" label="用户名" prepend-inner-icon="mdi-account-outline" autocomplete="off" hide-details />
                      <VTextField
                        v-model="draft.custom_qb_password" :type="showPassword ? 'text' : 'password'" label="密码" prepend-inner-icon="mdi-lock-outline"
                        :append-inner-icon="showPassword ? 'mdi-eye-off-outline' : 'mdi-eye-outline'" autocomplete="new-password" hide-details
                        @click:append-inner="showPassword = !showPassword"
                      />
                      <VTextField v-model="draft.custom_qb_save_path" class="span-2" label="下载保存路径（可选）" placeholder="/downloads" prepend-inner-icon="mdi-folder-outline" hide-details />
                    </template>
                  </div>
                </section>

                <section class="panel surface">
                  <header class="panel__head"><div><h2><VIcon icon="mdi-content-duplicate" size="20" />去重与死种</h2><p>避免同一资源重复下载，并自动替换没有做种的版本</p></div></header>
                  <div class="settings-grid">
                    <div class="switch-card span-2">
                      <VSwitch v-model="draft.highest_resolution_dedup" color="primary" hide-details inset label="同一资源只保留最佳版本" />
                      <p>择优顺序：分辨率 → 杜比视界 / HDR10+ / HDR10 / HDR → REMUX / 蓝光 / WEB-DL → 编码、位深、帧率 → 音轨 → 体积；枪版与 AI 放大版降级。升级时先暂停旧版本，新版本下载完成后才删除，已完成的内容不会删除。</p>
                    </div>
                    <div class="switch-card span-2">
                      <VSwitch v-model="draft.avoid_dead_seeds" color="warning" hide-details inset label="避开死种并自动切换可下载版本" />
                      <p>持续无做种且无速度超过等待时间后，切换到 RSS 中保存的备用版本；没有完整副本也没有备用版本时保留原任务。</p>
                    </div>
                    <template v-if="draft.avoid_dead_seeds">
                      <VTextField v-model.number="draft.dead_seed_wait_minutes" type="number" min="1" label="死种判定等待" suffix="分钟" hide-details />
                      <VTextField v-model.number="draft.dead_seed_min_seeders" type="number" min="0" label="最低做种数" suffix="个" hide-details />
                      <VSwitch v-model="draft.dead_seed_delete_files" class="span-2" label="删除死种时同时删除文件" color="error" hide-details inset />
                    </template>
                  </div>
                </section>

                <section class="panel surface">
                  <header class="panel__head"><div><h2><VIcon icon="mdi-rocket-launch-outline" size="20" />追新加速</h2><p>缩短从发布到开始下载、再到跑满速度的时间</p></div></header>
                  <div class="settings-grid">
                    <div class="switch-card span-2">
                      <VSwitch v-model="draft.fast_start" color="primary" hide-details inset label="新任务强制开始并立即汇报" />
                      <p>跳过 qBittorrent 的排队上限立即开始下载，并马上向 tracker 汇报获取 peer。</p>
                    </div>
                    <VTextField v-model.number="draft.rss_parallel" type="number" min="1" max="16" label="RSS 并行抓取数" suffix="个" hint="所有站点同时抓取，延迟取决于最慢的一个" persistent-hint hide-details="auto" />
                    <VTextField v-model.number="draft.reannounce_window_minutes" type="number" min="0" max="120" label="新任务未起速时重新汇报" suffix="分钟内" hint="随免费期检查执行，0 关闭" persistent-hint hide-details="auto" />
                    <VTextField
                      v-model.number="draft.best_version_wait_minutes" class="span-2" type="number" min="0" max="240" label="等待更优版本" suffix="分钟"
                      :hint="Number(draft.best_version_wait_minutes) > 0 ? '发布未满该时长的种子暂缓下载，期间出现更高画质则直接下载更优版本；会超出发种时间范围时立即下载' : '0 = 命中即下载（最快）；之后出现更高画质会自动升级替换'"
                      persistent-hint hide-details="auto"
                    />
                  </div>
                </section>

                <section class="panel surface">
                  <header class="panel__head"><div><h2><VIcon icon="mdi-timer-cog-outline" size="20" />调度与请求</h2><p>保存后立即更新定时任务</p></div></header>
                  <div class="settings-grid settings-grid--3">
                    <VTextField v-model.number="draft.rss_interval_minutes" type="number" min="1" label="RSS 刷新间隔" suffix="分钟" hide-details />
                    <VTextField v-model.number="draft.free_monitor_interval_minutes" type="number" min="1" label="免费期 / 死种检查间隔" suffix="分钟" hide-details />
                    <VTextField v-model.number="draft.cleanup_interval_minutes" type="number" min="1" label="自动删种间隔" suffix="分钟" hide-details />
                    <VTextField v-model.number="draft.request_timeout_seconds" type="number" min="5" max="120" label="RSS 请求超时" suffix="秒" hide-details />
                    <VTextField v-model.number="draft.history_limit" type="number" min="50" max="5000" label="历史记录上限" suffix="条" hide-details />
                  </div>
                </section>

                <section class="panel surface site-settings" :style="{ '--site-color': siteColor(selectedIndex) }">
                  <header class="panel__head"><div><h2><VIcon icon="mdi-web" size="20" />站点默认认证：{{ selectedSite.name }}</h2><p>仅作用于当前站点；RSS 任务内的「认证 / 防 403」可单独覆盖</p></div></header>
                  <div class="settings-grid">
                    <VTextField v-model="selectedSite.uid" label="站点 UID（可选）" hint="自动补到 RSS / 详情地址" persistent-hint hide-details="auto" />
                    <VTextField v-model="selectedSite.passkey" type="password" label="站点 Passkey（可选）" hint="用于站点身份识别，降低 403" persistent-hint autocomplete="new-password" hide-details="auto" />
                    <VTextField v-model="selectedSite.user_agent" class="span-2" label="自定义 User-Agent（可选）" clearable hide-details />
                    <VSwitch v-model="selectedSite.use_proxy" label="RSS 请求使用 MoviePilot 代理" color="primary" hide-details inset />
                  </div>
                </section>
              </div>
            </VWindowItem>
          </VWindow>
        </template>

        <div v-else class="empty-state empty-workspace surface">
          <VIcon icon="mdi-web-plus" size="56" color="primary" />
          <strong>还没有站点</strong>
          <span>先创建一个站点，再为它添加 RSS 选种任务和删种规则</span>
          <VBtn color="primary" variant="flat" prepend-icon="mdi-plus" @click="addSite">创建第一个站点</VBtn>
        </div>
      </main>
    </div>

    <VDialog v-model="authDialog" max-width="52rem" scrollable>
      <VCard v-if="authRule">
        <VCardTitle class="dialog-title"><VIcon icon="mdi-shield-key-outline" color="primary" />任务认证与防 403<span class="muted">· {{ authRule.name }}</span></VCardTitle>
        <VCardText>
          <p class="block-muted auth-help">仅作用于当前 RSS 任务。填写的值优先于站点默认值；留空则继承站点设置或 MoviePilot 站点 Cookie。</p>
          <div class="rule-grid">
            <VTextField v-model="authRule.uid" label="UID" placeholder="站点用户 UID" hide-details />
            <VTextField v-model="authRule.passkey" label="Passkey" type="password" placeholder="站点 Passkey" autocomplete="new-password" hide-details />
            <VTextField v-model="authRule.rss_key" label="RSS 密钥" type="password" placeholder="站点提供的 RSS Key" autocomplete="new-password" hide-details />
            <VTextField v-model="authRule.rss_key_name" label="RSS 密钥参数名" placeholder="默认 rsskey，也可能是 authkey" hide-details />
            <VTextarea v-model="authRule.cookie" class="span-2" label="Cookie（可选）" placeholder="从浏览器复制的完整 Cookie，例如 c_secure_uid=...; c_secure_pass=..." rows="3" auto-grow hide-details />
            <VTextField v-model="authRule.user_agent" label="User-Agent（可选）" placeholder="留空使用站点/MoviePilot 默认值" hide-details />
            <VTextField v-model="authRule.referer" label="Referer（可选）" placeholder="https://站点域名/" hide-details />
            <VSelect
              v-model="authRule.use_proxy" class="span-2" label="代理"
              :items="[{ title: '继承站点设置', value: null }, { title: '使用代理', value: true }, { title: '不使用代理', value: false }]" hide-details
            />
          </div>
          <VAlert class="auth-alert" type="info" variant="tonal" density="compact">NexusPHP 类站点若 RSS 不含促销信息，建议填写 Cookie；UID / Passkey 会自动补到 RSS 和详情地址。</VAlert>
        </VCardText>
        <VCardActions><VSpacer /><VBtn color="primary" variant="tonal" @click="authRule = null">完成</VBtn></VCardActions>
      </VCard>
    </VDialog>

    <VDialog v-model="deleteSiteDialog" max-width="28rem">
      <VCard title="删除站点">
        <VCardText>删除「{{ selectedSite?.name }}」及其所有规则？下载器中的现有任务不会被删除。删除后需点击保存才会生效。</VCardText>
        <VCardActions><VSpacer /><VBtn variant="text" @click="deleteSiteDialog = false">取消</VBtn><VBtn color="error" variant="flat" @click="confirmDeleteSite">删除</VBtn></VCardActions>
      </VCard>
    </VDialog>

    <VDialog v-model="closeDialog" max-width="26rem">
      <VCard title="有未保存的修改">
        <VCardText>关闭后当前修改将丢失。</VCardText>
        <VCardActions>
          <VSpacer />
          <VBtn variant="text" @click="closeDialog = false">继续编辑</VBtn>
          <VBtn color="error" variant="text" @click="discardAndClose">放弃修改</VBtn>
          <VBtn color="primary" variant="flat" :loading="saving" @click="saveAndClose">保存并关闭</VBtn>
        </VCardActions>
      </VCard>
    </VDialog>
  </div>
</template>

<style scoped>
.tracker {
  --bft-border: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
  --bft-radius: var(--app-surface-radius, 12px);
  --bft-muted: rgba(var(--v-theme-on-surface), var(--v-medium-emphasis-opacity));
  display: flex; flex-direction: column; gap: 14px; min-inline-size: 0; padding: 16px;
}
.tracker--compact { padding: 18px 20px; }
.surface { border: var(--app-surface-border, var(--bft-border)); border-radius: var(--bft-radius); background: rgb(var(--v-theme-surface)); }
.muted { color: var(--bft-muted); font-weight: 400; }
.mb-3 { margin-block-end: 12px; }

/* header */
.tracker__header { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.tracker__identity { display: flex; align-items: center; gap: 12px; min-inline-size: 0; }
.brand-mark { display: grid; place-items: center; inline-size: 44px; block-size: 44px; flex: 0 0 auto; border-radius: 12px; color: #fff; background: linear-gradient(135deg, rgb(var(--v-theme-primary)), #ff8a3d); box-shadow: 0 4px 14px rgba(var(--v-theme-primary), .3); }
.brand-text { min-inline-size: 0; }
.brand-text h1 { display: flex; align-items: center; gap: 8px; margin: 0; font-size: 1.25rem; line-height: 1.3; }
.brand-text h1 small { color: var(--bft-muted); font-size: .78rem; font-weight: 500; }
.brand-text p { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 10px; margin: 3px 0 0; color: var(--bft-muted); font-size: .82rem; }
.state-dot { inline-size: 8px; block-size: 8px; border-radius: 50%; background: rgba(var(--v-theme-on-surface), .3); }
.state-dot--on { background: rgb(var(--v-theme-success)); box-shadow: 0 0 0 3px rgba(var(--v-theme-success), .2); }
.job-pill { display: inline-flex; align-items: center; gap: 5px; padding: 1px 8px; border-radius: 99px; color: rgb(var(--v-theme-primary)); background: rgba(var(--v-theme-primary), .1); font-size: .75rem; }
.tracker__actions { display: flex; align-items: center; gap: 6px; }
.dirty-hint { display: flex; align-items: center; color: rgb(var(--v-theme-warning)); font-size: .85rem; white-space: nowrap; }
.fade-enter-active, .fade-leave-active { transition: opacity .2s; }
.fade-enter-from, .fade-leave-to { opacity: 0; }
.inline-link { color: rgb(var(--v-theme-primary)); font-weight: 600; }

/* layout */
.tracker__loading, .empty-workspace { min-block-size: 24rem; }
.tracker__layout { display: grid; grid-template-columns: 15.5rem minmax(0, 1fr); align-items: start; gap: 16px; }
.workspace { display: flex; flex-direction: column; gap: 12px; min-inline-size: 0; }

/* site rail */
.site-rail { position: sticky; top: 76px; display: flex; flex-direction: column; gap: 10px; max-block-size: calc(100dvh - 100px); padding: 12px; }
.site-rail__head { display: flex; align-items: center; justify-content: space-between; padding-inline: 4px; }
.site-list { display: flex; flex-direction: column; gap: 6px; min-block-size: 0; overflow-y: auto; }
.rail-empty { padding: 16px 4px; font-size: .85rem; text-align: center; }
.site-item { display: flex; align-items: center; gap: 10px; inline-size: 100%; padding: 9px 10px; border: 1px solid transparent; border-radius: 10px; color: inherit; background: transparent; font: inherit; text-align: start; cursor: pointer; transition: background .15s, border-color .15s; }
.site-item:hover { background: rgba(var(--v-theme-on-surface), .05); }
.site-item--active { border-color: color-mix(in srgb, var(--site-color) 45%, transparent); background: color-mix(in srgb, var(--site-color) 12%, transparent); }
.site-item--off { opacity: .6; }
.site-item__avatar { display: grid; place-items: center; inline-size: 32px; block-size: 32px; flex: 0 0 auto; border-radius: 9px; color: #fff; background: var(--site-color); font-size: .9rem; font-weight: 700; }
.site-item__avatar--lg { inline-size: 40px; block-size: 40px; border-radius: 11px; font-size: 1.05rem; }
.site-item__body { display: flex; flex: 1 1 auto; flex-direction: column; min-inline-size: 0; }
.site-item__body strong { overflow: hidden; font-size: .92rem; text-overflow: ellipsis; white-space: nowrap; }
.site-item__body small { color: var(--bft-muted); font-size: .74rem; }
.site-item__count { min-inline-size: 22px; padding: 1px 7px; border-radius: 99px; color: var(--site-color); background: color-mix(in srgb, var(--site-color) 15%, transparent); font-size: .74rem; font-weight: 700; text-align: center; }
.mobile-site { display: none; }

/* site head */
.site-head { display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 10px 14px; border-inline-start: 4px solid var(--site-color); }
.site-head__name { display: flex; flex: 1 1 auto; align-items: center; gap: 12px; min-inline-size: 0; }
.site-name-field { max-inline-size: 26rem; }
.site-head__actions { display: flex; align-items: center; gap: 4px; }
.tab-count { margin-inline-start: 6px; padding: 0 6px; border-radius: 99px; background: rgba(var(--v-theme-on-surface), .08); font-size: .72rem; line-height: 1.5; }
.tracker-window { padding-block-start: 4px; overflow: visible; }

/* stats */
.stats { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; margin-block-end: 12px; }
.stat { position: relative; display: flex; flex-direction: column; gap: 2px; padding: 14px 16px; overflow: hidden; }
.stat span { color: var(--bft-muted); font-size: .82rem; }
.stat strong { font-size: 1.45rem; line-height: 1.3; }
.stat strong em { color: var(--bft-muted); font-size: .95rem; font-style: normal; font-weight: 500; }
.stat__speed { font-size: 1.15rem !important; }
.stat small { color: var(--bft-muted); font-size: .75rem; }
.stat__icon { position: absolute; inset: 14px 14px auto auto; opacity: .85; }
.run-strip { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; margin-block-end: 12px; }
.run-card { display: flex; flex-direction: column; align-items: flex-start; gap: 6px; padding: 12px 14px; }
.run-card--error { border-color: rgba(var(--v-theme-error), .5); }
.run-card__head { display: flex; justify-content: space-between; inline-size: 100%; gap: 8px; font-size: .88rem; }
.run-card__head .muted { font-size: .76rem; }
.run-card__result { display: -webkit-box; overflow: hidden; color: var(--bft-muted); font-size: .8rem; -webkit-box-orient: vertical; -webkit-line-clamp: 2; }
.run-card--error .run-card__result { color: rgb(var(--v-theme-error)); }

/* panels */
.panel { min-inline-size: 0; padding: 16px; }
.panel__head { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; margin-block-end: 14px; }
.panel__head h2 { display: flex; align-items: center; gap: 8px; margin: 0; font-size: 1.08rem; line-height: 1.4; }
.panel__head p { margin: 2px 0 0; color: var(--bft-muted); font-size: .82rem; }
.search-field { flex: 0 1 16rem; min-inline-size: 12rem; }
.filter-chips { display: flex; flex-wrap: wrap; gap: 6px; margin-block-end: 10px; }
.chip-count { margin-inline-start: 5px; opacity: .7; font-size: .72rem; }

/* tasks */
.task-table { background: transparent; }
.task-name { display: flex; flex-direction: column; gap: 2px; max-inline-size: 34rem; padding-block: 6px; }
.task-name strong { display: -webkit-box; overflow: hidden; font-size: .88rem; font-weight: 600; overflow-wrap: anywhere; -webkit-box-orient: vertical; -webkit-line-clamp: 2; }
.task-name small { color: var(--bft-muted); font-size: .75rem; }
.tag { padding: 0 5px; border-radius: 4px; background: rgba(var(--v-theme-primary), .1); color: rgb(var(--v-theme-primary)); }
.progress-cell { display: grid; grid-template-columns: minmax(4rem, 1fr) 3rem; align-items: center; gap: 8px; font-size: .8rem; }
.task-cards { display: none; flex-direction: column; gap: 8px; }
.task-card { display: flex; flex-direction: column; gap: 8px; padding: 12px; border: var(--bft-border); border-radius: 10px; }
.task-card__head { display: flex; align-items: flex-start; justify-content: space-between; gap: 8px; }
.task-card__head strong { font-size: .85rem; font-weight: 600; overflow-wrap: anywhere; }
.task-card__head > :last-child { flex: 0 0 auto; }
.task-card__meta { display: flex; flex-wrap: wrap; gap: 4px 12px; color: var(--bft-muted); font-size: .76rem; }
.block-muted { display: block; color: var(--bft-muted); font-size: .75rem; }
.empty-table { display: flex; flex-direction: column; align-items: center; gap: 8px; padding: 32px 12px; color: var(--bft-muted); text-align: center; }
.empty-state { display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 10px; min-block-size: 18rem; padding: 24px; color: var(--bft-muted); text-align: center; }
.empty-state strong { color: rgba(var(--v-theme-on-surface), var(--v-high-emphasis-opacity)); font-size: 1.05rem; }
.empty-state span { max-inline-size: 26rem; font-size: .85rem; }

/* rss rules */
.rule-list { margin-block-start: 4px; }
.rule--off { opacity: .65; }
.rule-title { display: flex; align-items: center; gap: 10px; min-inline-size: 0; inline-size: 100%; }
.rule-title__switch { flex: 0 0 auto; }
.rule-title__text { display: flex; flex-direction: column; gap: 4px; min-inline-size: 0; }
.rule-title__text strong { overflow-wrap: anywhere; }
.rule-title__meta { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 6px; font-size: .74rem; }
.meta-chip { display: inline-flex; align-items: center; gap: 3px; padding: 0 7px; border-radius: 99px; background: rgba(var(--v-theme-on-surface), .07); line-height: 1.6; }
.meta-chip--auth { color: rgb(var(--v-theme-success)); background: rgba(var(--v-theme-success), .12); }
.form-section { padding-block: 6px 10px; }
.form-section + .form-section { border-block-start: 1px dashed rgba(var(--v-border-color), var(--v-border-opacity)); padding-block-start: 12px; }
.form-section__label { margin-block-end: 8px; color: rgb(var(--v-theme-primary)); font-size: .78rem; font-weight: 600; letter-spacing: .02em; }
.rule-grid, .settings-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; }
.settings-grid--3 { grid-template-columns: repeat(3, minmax(0, 1fr)); }
.span-2 { grid-column: 1 / -1; }
.range-control { display: flex; flex-direction: column; gap: 6px; min-inline-size: 0; }
.range-control > span { color: var(--bft-muted); font-size: .8rem; }
.range-fields { display: grid; grid-template-columns: minmax(0, 1fr) auto minmax(0, 1fr); align-items: center; gap: 8px; }
.range-fields b { color: var(--bft-muted); font-weight: 400; }
.value-unit { display: grid; grid-template-columns: minmax(4.5rem, 1fr) minmax(5.5rem, .8fr); gap: 6px; min-inline-size: 0; }
.rule-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin-block-start: 8px; padding-block-start: 10px; border-block-start: 1px solid rgba(var(--v-border-color), var(--v-border-opacity)); }

/* cleanup */
.cleanup-list { display: flex; flex-direction: column; gap: 10px; }
.cleanup-rule { display: grid; grid-template-columns: 30px minmax(0, 1fr) 36px; align-items: start; gap: 12px; padding: 14px; border: var(--bft-border); border-radius: 10px; }
.order { display: grid; place-items: center; inline-size: 28px; block-size: 28px; margin-block-start: 4px; border-radius: 50%; color: rgb(var(--v-theme-on-primary)); background: rgb(var(--v-theme-primary)); font-size: .8rem; font-weight: 700; }
.cleanup-body { display: flex; flex-direction: column; gap: 8px; min-inline-size: 0; }
.cleanup-fields { display: grid; grid-template-columns: 1fr 1.6fr minmax(8rem, .7fr) minmax(7rem, .6fr); gap: 10px; min-inline-size: 0; }
.cleanup-foot { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 14px; font-size: .8rem; }
.cleanup-foot b { color: rgba(var(--v-theme-on-surface), var(--v-high-emphasis-opacity)); }
.vertical-actions { display: flex; flex-direction: column; gap: 2px; }

/* history */
.history-list { display: flex; flex-direction: column; }
.history-list article { display: grid; grid-template-columns: auto minmax(0, 1fr) auto; align-items: start; gap: 12px; padding: 11px 4px; border-block-end: 1px solid rgba(var(--v-border-color), var(--v-border-opacity)); }
.history-list article:last-of-type { border-block-end: 0; }
.history-body { display: flex; flex-direction: column; gap: 3px; min-inline-size: 0; }
.history-title { display: flex; align-items: center; gap: 8px; min-inline-size: 0; }
.history-title a, .history-title strong { overflow: hidden; font-size: .9rem; font-weight: 600; text-overflow: ellipsis; white-space: nowrap; }
.history-title a { color: rgb(var(--v-theme-primary)); text-decoration: none; }
.history-title a:hover { text-decoration: underline; }
.history-result { color: var(--bft-muted); font-size: .8rem; overflow-wrap: anywhere; }
.link-btn { align-self: flex-start; padding: 0; border: 0; color: rgb(var(--v-theme-primary)); background: none; font: inherit; font-size: .76rem; cursor: pointer; }
.history-detail { display: flex; flex-direction: column; gap: 4px; padding: 8px 10px; border-radius: 8px; background: rgba(var(--v-theme-on-surface), .04); font-size: .78rem; }
.history-detail span { overflow-wrap: anywhere; color: var(--bft-muted); }
.history-detail b { margin-inline-end: 6px; color: rgba(var(--v-theme-on-surface), var(--v-high-emphasis-opacity)); font-weight: 600; }
.history-list time { color: var(--bft-muted); font-size: .76rem; white-space: nowrap; }

/* settings */
.settings-stack { display: flex; flex-direction: column; gap: 12px; }
.mode-toggle { margin-block-end: 14px; }
.switch-card { padding: 4px 14px 10px; border: var(--bft-border); border-radius: 10px; }
.switch-card p { margin: -4px 0 0 52px; color: var(--bft-muted); font-size: .78rem; line-height: 1.5; }
.site-settings { border-inline-start: 4px solid var(--site-color); }
.dialog-title { display: flex; align-items: center; gap: 8px; }
.dialog-title .muted { overflow: hidden; font-size: .9rem; text-overflow: ellipsis; white-space: nowrap; }
.auth-help { margin-block-end: 14px; }
.auth-alert { margin-block-start: 14px; }

@media (max-width: 1279px) {
  .cleanup-fields { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .stats { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@media (min-width: 960px) {
  .tracker--compact { block-size: calc(100dvh - 48px); min-block-size: 0; overflow: hidden; }
  .tracker--compact .tracker__layout { flex: 1 1 auto; min-block-size: 0; overflow: hidden; block-size: 100%; }
  .tracker--compact .site-rail { position: static; block-size: 100%; max-block-size: none; }
  .tracker--compact .workspace { block-size: 100%; padding-inline-end: 4px; overflow-y: auto; }
}
@media (max-width: 959px) {
  .tracker { padding: 12px; }
  .site-rail { display: none; }
  .mobile-site { display: flex; align-items: center; gap: 8px; }
  .tracker__layout { grid-template-columns: 1fr; }
  .rule-grid, .settings-grid, .settings-grid--3, .run-strip { grid-template-columns: 1fr; }
  .span-2 { grid-column: auto; }
}
@media (max-width: 699px) {
  .brand-text p, .dirty-undo { display: none; }
  .brand-mark { inline-size: 38px; block-size: 38px; }
  .site-head { align-items: stretch; flex-direction: column; }
  .site-head__actions { justify-content: space-between; }
  .panel__head { flex-direction: column; }
  .search-field { flex-basis: auto; inline-size: 100%; }
  .stats { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .stat strong { font-size: 1.15rem; }
  .task-table { display: none; }
  .task-cards { display: flex; }
  .run-card { flex-direction: row; flex-wrap: wrap; align-items: center; }
  .run-card__result { flex: 1 1 60%; }
  .cleanup-rule { grid-template-columns: 28px minmax(0, 1fr); }
  .vertical-actions { grid-column: 2; flex-direction: row; }
  .cleanup-fields { grid-template-columns: 1fr; }
  .range-fields { grid-template-columns: 1fr; }
  .range-fields > b { text-align: center; }
  .history-list article { grid-template-columns: auto minmax(0, 1fr); }
  .history-list time { grid-column: 2; }
  .switch-card p { margin-inline-start: 0; }
}
</style>
