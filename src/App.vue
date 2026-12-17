<script setup>
import { computed, onMounted, ref } from 'vue'
import DOMPurify from 'dompurify'
import { marked } from 'marked'

const sessionStorageKey = 'zhiwei-research-session-id'
const sessionId = sessionStorage.getItem(sessionStorageKey) || crypto.randomUUID()
sessionStorage.setItem(sessionStorageKey, sessionId)
const authStorageKey = 'zhiwei-research-access-token'
const authToken = ref(sessionStorage.getItem(authStorageKey) || '')
const usernameStorageKey = 'zhiwei-research-username'
const currentUsername = ref(sessionStorage.getItem(usernameStorageKey) || '')
const loginUsername = ref('')
const loginPassword = ref('')
const loginError = ref('')

const topic = ref('')
const planMode = ref(false)
const pendingTaskStorageKey = 'zhiwei-pending-task-id'
const taskId = ref(localStorage.getItem(pendingTaskStorageKey) || '')
const planQuestions = ref([])
const planExpiresAt = ref('')
const planBusy = ref(false)
let restorePollTimer = null
const resumeAttemptedTaskIds = new Set()
const status = ref('idle')
const progress = ref(0)
const activeStage = ref(-1)
const stageStatuses = ref(['waiting', 'waiting', 'waiting', 'waiting'])
const error = ref('')
const requestError = ref('')
const report = ref(null)
const renderedReport = computed(() => report.value
  ? DOMPurify.sanitize(marked.parse(report.value.content))
  : '')

const stages = [
  { title: '拆分研究问题', detail: '将主题拆解为可验证的研究问题' },
  { title: '检索公开资料', detail: '扩展细分问题并查找来源' },
  { title: '检查证据覆盖', detail: '评分、过滤并补齐证据缺口' },
  { title: '生成研究报告', detail: '汇总研究结果并形成 Markdown 报告' },
]

const isRunning = computed(() => status.value === 'running')
const isAwaitingPlan = computed(() => status.value === 'awaiting_plan')
const formattedStatus = computed(() => {
  if (status.value === 'done') return '研究已完成'
  if (status.value === 'running') return '正在研究'
  if (status.value === 'error') return '研究失败'
  if (isAwaitingPlan.value) return '等待计划确认'
  if (status.value === 'cancelled') return '计划已取消'
  if (status.value === 'timed_out') return '计划已超时'
  return '等待开始'
})

async function login() {
  loginError.value = ''
  try {
    const response = await fetch('/auth/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ username: loginUsername.value, password: loginPassword.value }),
    })
    const payload = await response.json().catch(() => ({}))
    if (!response.ok) throw new Error(errorMessage(payload.detail))
    authToken.value = payload.access_token
    sessionStorage.setItem(authStorageKey, payload.access_token)
    currentUsername.value = loginUsername.value.trim()
    sessionStorage.setItem(usernameStorageKey, currentUsername.value)
    loginPassword.value = ''
    await restorePendingPlan()
  } catch (cause) {
    loginError.value = cause instanceof TypeError
      ? '无法连接研究服务，请确认 FastAPI 已启动。'
      : cause.message || '登录失败，请重试。'
  }
}

function logout() {
  authToken.value = ''
  sessionStorage.removeItem(authStorageKey)
  currentUsername.value = ''
  sessionStorage.removeItem(usernameStorageKey)
  status.value = 'idle'
  report.value = null
  if (restorePollTimer) clearTimeout(restorePollTimer)
  restorePollTimer = null
}

onMounted(restorePendingPlan)

async function restorePendingPlan() {
  if (!authToken.value || !taskId.value) return
  try {
    const response = await fetch(`/research/tasks/${encodeURIComponent(taskId.value)}`, {
      headers: { Authorization: `Bearer ${authToken.value}` },
    })
    if (response.status === 401) return logout()
    if (!response.ok) return clearPendingTask()
    const task = await response.json()
    if (['queued', 'running'].includes(task.status)) {
      topic.value = task.topic
      planMode.value = Boolean(task.plan_mode)
      status.value = 'running'
      const savedStages = task.stage_status || {}
      stageStatuses.value = ['plan_research', 'search_web', 'review_evidence', 'write_report'].map((name) => savedStages[name] || 'waiting')
      activeStage.value = stageStatuses.value.findIndex((stage) => stage === 'running')
      progress.value = stageStatuses.value[0] === 'completed' ? 30 : 8
      if (restorePollTimer) clearTimeout(restorePollTimer)
      restorePollTimer = setTimeout(restorePendingPlan, 1500)
      return
    }
    if (restorePollTimer) clearTimeout(restorePollTimer)
    restorePollTimer = null
    if (task.status === 'awaiting_plan') {
      topic.value = task.topic
      planMode.value = true
      planQuestions.value = [...(task.questions || [])]
      planExpiresAt.value = task.plan_expires_at || ''
      stageStatuses.value = ['completed', 'waiting', 'waiting', 'waiting']
      progress.value = 30
      status.value = 'awaiting_plan'
    } else if (task.status === 'interrupted') {
      topic.value = task.topic
      planMode.value = Boolean(task.plan_mode)
      report.value = null
      const savedStages = task.stage_status || {}
      stageStatuses.value = ['plan_research', 'search_web', 'review_evidence', 'write_report'].map((name) => savedStages[name] || 'waiting')
      activeStage.value = stageStatuses.value.findIndex((stage) => stage !== 'completed')
      progress.value = [8, 30, 56, 78][Math.max(activeStage.value, 0)]
      status.value = 'running'
      requestError.value = ''
      if (resumeAttemptedTaskIds.has(taskId.value)) {
        restorePollTimer = setTimeout(restorePendingPlan, 1500)
        return
      }
      resumeAttemptedTaskIds.add(taskId.value)
      try {
        const resumeResponse = await fetch(`/research/tasks/${encodeURIComponent(taskId.value)}/resume`, {
          method: 'POST',
          headers: { Authorization: `Bearer ${authToken.value}` },
        })
        await consumeResearchStream(resumeResponse)
      } catch (cause) {
        requestError.value = cause instanceof TypeError
          ? '恢复连接中断；任务状态已保留，刷新页面可再次检查。'
          : cause.message || '自动恢复失败。'
        // The resume request is claimed atomically on the server. After a lost
        // SSE connection, poll state rather than issuing another resume.
        restorePollTimer = setTimeout(restorePendingPlan, 1500)
      }
    } else if (task.status === 'timed_out') {
      status.value = 'timed_out'
      requestError.value = '计划超过 30 分钟未确认，已自动结束。'
      clearPendingTask()
    } else if (task.status === 'cancelled') {
      status.value = 'cancelled'
      clearPendingTask()
    } else if (task.status === 'completed') {
      topic.value = task.topic
      report.value = {
        title: task.topic,
        content: task.report || '',
        sources: task.sources || [],
        coverageReviews: task.graph_state?.coverage_reviews || [],
        updatedAt: new Date(task.updated_at || task.created_at).toLocaleString('zh-CN'),
      }
      stageStatuses.value = stages.map(() => 'completed')
      progress.value = 100
      status.value = 'done'
      clearPendingTask()
    } else if (task.status === 'failed') {
      status.value = 'error'
      requestError.value = task.error || '研究任务未能完成。'
      clearPendingTask()
    }
  } catch {
    // A pending task remains recoverable from SQLite on the next page load.
  }
}

function clearPendingTask() {
  if (restorePollTimer) clearTimeout(restorePollTimer)
  restorePollTimer = null
  taskId.value = ''
  localStorage.removeItem(pendingTaskStorageKey)
}

function errorMessage(detail) {
  if (typeof detail === 'string') return detail
  if (Array.isArray(detail)) {
    return detail.map((item) => item.msg || JSON.stringify(item)).join('；')
  }
  return '研究服务暂时无法完成请求，请稍后重试。'
}

async function startResearch() {
  if (isRunning.value || isAwaitingPlan.value) return
  const cleanTopic = topic.value.trim()
  if (!cleanTopic) {
    error.value = '请输入研究主题'
    return
  }

  error.value = ''
  requestError.value = ''
  report.value = null
  progress.value = 8
  activeStage.value = -1
  stageStatuses.value = stages.map(() => 'waiting')
  status.value = 'running'

  try {
    const response = await fetch('/research/stream', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Authorization: `Bearer ${authToken.value}`,
      },
      body: JSON.stringify({ topic: cleanTopic, session_id: sessionId, plan_mode: planMode.value }),
    })

    await consumeResearchStream(response, { allowPlan: planMode.value })
  } catch (cause) {
    status.value = 'error'
    requestError.value = cause instanceof TypeError
      ? '无法连接研究服务，请确认 FastAPI 已启动并可访问。'
      : cause.message || '研究请求失败，请稍后重试。'
  }
}

async function consumeResearchStream(response, { allowPlan = false } = {}) {
  if (!response.ok) {
    const payload = await response.json().catch(() => ({}))
    if (response.status === 401) logout()
    throw new Error(errorMessage(payload.detail) || `请求失败（HTTP ${response.status}）`)
  }
  if (!response.body || !response.headers.get('content-type')?.includes('text/event-stream')) {
    throw new Error('研究服务没有返回有效的 SSE 事件流。')
  }
  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  let gotResult = false
  let gotPlan = false
  const handleFrame = (frame) => {
    const lines = frame.split(/\r?\n/)
    const eventName = lines.find((line) => line.startsWith('event:'))?.slice(6).trim()
    const data = lines.filter((line) => line.startsWith('data:')).map((line) => line.slice(5).trimStart()).join('\n')
    if (!eventName || !data) return
    const payload = JSON.parse(data)
    if (eventName === 'task') {
      taskId.value = payload.id || taskId.value
      if (taskId.value) localStorage.setItem(pendingTaskStorageKey, taskId.value)
    } else if (eventName === 'plan') {
      if (!allowPlan || !Array.isArray(payload.questions) || !payload.task_id) {
        throw new Error('研究服务返回了无法识别的研究计划。')
      }
      taskId.value = payload.task_id
      localStorage.setItem(pendingTaskStorageKey, taskId.value)
      planQuestions.value = [...payload.questions]
      planExpiresAt.value = payload.expires_at || ''
      stageStatuses.value[0] = 'completed'
      progress.value = 30
      activeStage.value = 1
      status.value = 'awaiting_plan'
      gotPlan = true
    } else if (eventName === 'report_chunk' && typeof payload.text === 'string') {
      if (!report.value) report.value = { title: topic.value, content: '', sources: [], coverageReviews: [], updatedAt: new Date().toLocaleString('zh-CN') }
      report.value.content += payload.text
    } else if (eventName === 'node') {
      const index = { plan_research: 0, search_web: 1, review_evidence: 2, write_report: 3 }[payload.node]
      if (index === undefined) return
      if (payload.status === 'started') {
        stageStatuses.value[index] = 'running'
        activeStage.value = index
        progress.value = Math.max(progress.value, [8, 30, 56, 78][index])
      } else if (payload.status === 'completed') {
        stageStatuses.value[index] = 'completed'
        progress.value = [24, 52, 75, 96][index]
      } else if (payload.status === 'failed') stageStatuses.value[index] = 'failed'
    } else if (eventName === 'result') {
      report.value = { title: payload.topic, content: payload.report, sources: payload.sources || [], coverageReviews: payload.coverage_reviews || [], updatedAt: new Date().toLocaleString('zh-CN') }
      stageStatuses.value = stages.map(() => 'completed')
      progress.value = 100
      status.value = 'done'
      clearPendingTask()
      gotResult = true
    } else if (eventName === 'error') throw new Error(errorMessage(payload.detail))
  }
  while (true) {
    const { value, done } = await reader.read()
    buffer += decoder.decode(value || new Uint8Array(), { stream: !done })
    const frames = buffer.split(/\r?\n\r?\n/)
    buffer = frames.pop() || ''
    frames.forEach(handleFrame)
    if (done) break
  }
  if (buffer.trim()) handleFrame(buffer)
  if (!gotResult && !gotPlan) throw new Error('研究服务提前关闭了事件流，请重试。')
}

async function confirmPlan() {
  if (!taskId.value || planBusy.value) return
  const questions = planQuestions.value.map((question) => question.trim()).filter(Boolean)
  if (!questions.length) {
    requestError.value = '请至少保留一个研究问题。'
    return
  }
  planBusy.value = true
  requestError.value = ''
  status.value = 'running'
  try {
    const response = await fetch(`/research/tasks/${encodeURIComponent(taskId.value)}/confirm`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${authToken.value}` },
      body: JSON.stringify({ questions }),
    })
    await consumeResearchStream(response)
  } catch (cause) {
    if (cause.message?.includes('超时')) {
      status.value = 'timed_out'
      clearPendingTask()
    } else if (cause instanceof TypeError) {
      status.value = 'awaiting_plan'
    } else {
      await restorePendingPlan()
      if (!isAwaitingPlan.value) status.value = 'error'
    }
    requestError.value = cause instanceof TypeError ? '无法连接研究服务，请确认 FastAPI 已启动。' : cause.message || '确认计划失败。'
  } finally {
    planBusy.value = false
  }
}

async function cancelPlan() {
  if (!taskId.value || planBusy.value) return
  planBusy.value = true
  try {
    const response = await fetch(`/research/tasks/${encodeURIComponent(taskId.value)}/cancel`, {
      method: 'POST', headers: { Authorization: `Bearer ${authToken.value}` },
    })
    const payload = await response.json().catch(() => ({}))
    if (!response.ok) throw new Error(errorMessage(payload.detail))
    status.value = 'cancelled'
    clearPendingTask()
  } catch (cause) {
    requestError.value = cause.message || '取消计划失败。'
  } finally {
    planBusy.value = false
  }
}

async function copyReport() {
  if (!report.value) return
  try {
    await navigator.clipboard.writeText(`# ${report.value.title}\n\n${report.value.content}`)
  } catch {
    requestError.value = '复制失败，请检查浏览器的剪贴板权限。'
  }
}

</script>

<template>
    <section v-if="!authToken" class="auth-screen">
      <form class="auth-card" @submit.prevent="login">
        <div class="auth-brand"><span class="brand-mark"><span></span><span></span><span></span><span></span></span><span>知微<span class="brand-en">RESEARCH</span></span></div>
        <div class="auth-eyebrow">PRIVATE RESEARCH WORKSPACE</div>
        <h1>欢迎回来。</h1>
        <p>登录后继续你的研究与对话。</p>
        <label for="login-username">用户名</label>
        <input id="login-username" v-model="loginUsername" autocomplete="username" required />
        <label for="login-password">密码</label>
        <input id="login-password" v-model="loginPassword" type="password" autocomplete="current-password" required />
        <div v-if="loginError" class="login-error" role="alert">{{ loginError }}</div>
        <button class="start-button auth-submit" type="submit"><span>登录工作区</span><span class="button-arrow">↗</span></button>
        <small class="auth-local-note">凭证由本机服务端配置</small>
      </form>
    </section>

    <div v-else class="app-shell">
    <aside class="sidebar">
      <a class="brand" href="#top" aria-label="知微首页">
        <span class="brand-mark"><span></span><span></span><span></span><span></span></span>
        <span>知微<span class="brand-en">RESEARCH</span></span>
      </a>

      <div class="side-label">工作台</div>
      <button class="nav-item selected" type="button">
        <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 5.5A1.5 1.5 0 0 1 5.5 4h13A1.5 1.5 0 0 1 20 5.5v13a1.5 1.5 0 0 1-1.5 1.5h-13A1.5 1.5 0 0 1 4 18.5zM8 8h8M8 12h8M8 16h4" /></svg>
        <span>深度研究</span><span class="nav-dot"></span>
      </button>
      <div class="sidebar-bottom">
        <div class="local-note"><span class="local-icon">⌂</span><div><b>任务状态已持久化</b><small>刷新后可继续检查或恢复</small></div><span class="online-dot"></span></div>
        <div class="profile"><div class="avatar">{{ currentUsername.slice(0, 1) || '用' }}</div><div class="profile-name"><b>{{ currentUsername || '当前用户' }}</b><small>已登录工作区</small></div></div>
      </div>
    </aside>

    <main id="top" class="main-content">
      <header class="topbar">
        <div class="breadcrumb"><span>工作台</span><span class="crumb-slash">/</span><b>深度研究</b></div>
        <div class="topbar-right"><span class="saved-indicator"><i></i> 当前用户：{{ currentUsername || '已登录' }}</span><button class="logout-button" type="button" @click="logout">退出登录</button></div>
      </header>

      <div class="page-wrap">
        <section class="intro">
          <div class="eyebrow"><span class="eyebrow-line"></span> YOUR RESEARCH, IN DEPTH</div>
          <h1>让好奇，<em>有迹可循。</em></h1>
          <p>输入一个你想深入了解的问题，知微将为你梳理脉络、寻找证据，并生成一份有据可查的研究报告。</p>
        </section>

        <section class="research-card" aria-labelledby="topic-label">
          <div class="card-topline"><div><span class="step-index">01</span><span class="card-kicker">从一个问题开始</span></div><span class="input-hint">描述越具体，研究越深入</span></div>
          <label id="topic-label" class="topic-label" for="topic-input">你想研究什么？</label>
          <div class="input-wrap" :class="{ 'has-error': error }">
            <textarea id="topic-input" v-model="topic" rows="2" maxlength="240" placeholder="例如：新能源汽车电池回收的政策与商业模式" :disabled="isRunning || isAwaitingPlan" @input="error = ''" @keydown.ctrl.enter="startResearch" @keydown.meta.enter="startResearch"></textarea>
            <div class="input-footer"><span class="input-tip"><span class="sparkle">✳</span> 按 <kbd>⌘</kbd><kbd>↵</kbd> 快速开始</span><span class="char-count">{{ topic.length }} / 240</span></div>
          </div>
          <div v-if="error" class="error-message" role="alert"><span>!</span>{{ error }}</div>
          <div class="card-actions"><label class="plan-mode-toggle"><input v-model="planMode" type="checkbox" :disabled="isRunning || isAwaitingPlan"><span class="toggle-track"><i></i></span><span><b>计划模式</b><small>先审核研究问题</small></span></label><button class="start-button" type="button" :disabled="isRunning || isAwaitingPlan" @click="startResearch"><span>{{ isRunning ? '研究进行中' : status === 'done' ? '重新研究' : '开始研究' }}</span><span class="button-arrow">{{ isRunning ? '···' : '↗' }}</span></button></div>
        </section>

        <section v-if="status !== 'idle'" class="progress-section" aria-live="polite">
          <div class="section-heading"><div><span class="step-index">02</span><span class="card-kicker">研究进度</span></div><span class="status-pill" :class="status"><i></i>{{ formattedStatus }}</span></div>
          <div class="progress-card">
            <div class="progress-overview"><div><div class="progress-title">{{ status === 'error' ? '研究请求未完成' : isAwaitingPlan ? '研究计划待你确认' : isRunning ? activeStage >= 0 ? stages[activeStage]?.title + '中' : '等待研究服务' : status === 'done' ? '研究报告已准备就绪' : formattedStatus }}<span v-if="isRunning" class="ellipsis">...</span></div><div class="progress-subtitle">{{ status === 'done' ? '研究报告已从 FastAPI 接口返回' : isAwaitingPlan ? '规划已保存，确认后才会开始搜索' : isRunning ? '进度由后端 LangGraph 节点事件实时更新' : status === 'error' ? '请检查服务状态后重试' : '任务状态已保存' }}</div></div><div class="progress-percent">{{ status === 'error' ? '!' : progress }}<small v-if="status !== 'error'">%</small></div></div>
            <div class="progress-track"><div class="progress-fill" :class="{ failed: status === 'error' }" :style="{ width: `${progress}%` }"></div></div>
            <div class="stage-list"><div v-for="(stage, index) in stages" :key="stage.title" class="stage" :class="{ complete: stageStatuses[index] === 'completed', current: stageStatuses[index] === 'running', failed: stageStatuses[index] === 'failed' }"><span class="stage-check"><svg v-if="stageStatuses[index] === 'completed'" viewBox="0 0 16 16"><path d="m3.5 8 3 3 6-6" /></svg><span v-else-if="stageStatuses[index] === 'running'" class="stage-spinner"></span><span v-else-if="stageStatuses[index] === 'failed'" class="stage-failed">!</span><span v-else class="stage-number">0{{ index + 1 }}</span></span><span class="stage-copy"><b>{{ stage.title }}</b><small>{{ stage.detail }}</small></span><span class="stage-state">{{ stageStatuses[index] === 'completed' ? '已完成' : stageStatuses[index] === 'running' ? '进行中' : stageStatuses[index] === 'failed' ? '失败' : '待处理' }}</span></div></div>
            <div class="progress-foot" :class="{ 'error-foot': status === 'error' }"><span class="pulse-dot"></span>{{ status === 'done' ? '本次研究已完成' : status === 'awaiting_plan' ? '计划已保存，可稍后回来继续确认' : status === 'cancelled' ? '本次计划已取消' : status === 'timed_out' ? '计划超过 30 分钟未确认，已自动结束' : status === 'error' ? requestError : activeStage >= 0 ? `${stages[activeStage]?.title}：正在接收后端状态` : '正在连接研究服务并等待节点事件' }}<span v-if="status !== 'error'" class="foot-time">{{ status === 'done' ? '刚刚' : isAwaitingPlan ? '有效期 30 分钟' : '请保持页面开启' }}</span></div>
          </div>
        </section>

        <section v-if="isAwaitingPlan" class="plan-review-card" aria-labelledby="plan-review-title">
          <div class="plan-review-heading"><div><span class="step-index">审核</span><span id="plan-review-title" class="card-kicker">研究计划</span></div><span v-if="planExpiresAt" class="plan-expiry">确认截止 {{ new Date(planExpiresAt).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' }) }}</span></div>
          <p>规划 Agent 已生成研究问题。你可以编辑问题，确认后才会开始搜索。</p>
          <div class="plan-question-list"><label v-for="(question, index) in planQuestions" :key="index" class="plan-question"><span>Q{{ String(index + 1).padStart(2, '0') }}</span><textarea v-model="planQuestions[index]" rows="2" maxlength="1000" :aria-label="`研究问题 ${index + 1}`"></textarea><button type="button" aria-label="删除研究问题" :disabled="planQuestions.length <= 1" @click="planQuestions.splice(index, 1)">×</button></label></div>
          <button class="add-question-button" type="button" :disabled="planQuestions.length >= 10" @click="planQuestions.push('')">＋ 添加研究问题</button>
          <div v-if="requestError" class="error-message" role="alert">{{ requestError }}</div>
          <div class="plan-review-actions"><button class="cancel-plan-button" type="button" :disabled="planBusy" @click="cancelPlan">取消任务</button><button class="start-button" type="button" :disabled="planBusy" @click="confirmPlan"><span>{{ planBusy ? '正在启动研究' : '确认计划并开始搜索' }}</span><span class="button-arrow">{{ planBusy ? '···' : '↗' }}</span></button></div>
        </section>

        <section v-if="report" class="report-section">
          <div class="section-heading report-heading"><div><span class="step-index">03</span><span class="card-kicker">研究报告</span></div><button class="export-button" type="button" @click="copyReport"><svg viewBox="0 0 16 16" aria-hidden="true"><path d="M5 5V3h8v8h-2M3 5h8v8H3z" /></svg> 复制报告</button></div>
          <article class="report-card">
            <header class="report-header"><div class="report-tag"><span></span> 深度研究报告</div><div class="report-meta">{{ report.updatedAt }} <span class="meta-divider">·</span> {{ status === 'done' ? '研究完成' : status === 'error' ? '生成中断' : '实时生成中' }}</div><h2>{{ report.title }}</h2><p class="report-deck">{{ status === 'done' ? '以下内容来自研究服务返回的 Markdown 报告' : '报告正文正在随模型输出实时更新' }}</p></header>
            <div class="report-body">
              <section v-if="report.coverageReviews?.length" class="coverage-review-list">
                <h3>证据覆盖评分 <span class="source-count">1–5 分</span></h3>
                <article v-for="(review, index) in report.coverageReviews" :key="`${review.expanded_question}-${index}`" class="coverage-review-item">
                  <span class="coverage-score" :class="{ low: review.coverage_score < 3 || review.question_score < 3 }">覆盖 {{ review.coverage_score }}/5 · 匹配 {{ review.question_score }}/5</span>
                  <p>{{ review.expanded_question }}</p>
                  <small v-if="review.coverage_score < 3 || review.question_score < 3">证据不充分：{{ review.missing_aspects?.join('；') || '缺少可接受的直接来源' }}</small>
                </article>
              </section>
              <div class="report-markdown" v-html="renderedReport"></div>
              <section v-if="report.sources?.length" class="report-sources">
                <h3><span class="block-icon">↗</span> 参考来源 <span class="source-count">{{ report.sources.length }}</span></h3>
                <div class="source-list structured-source-list">
                  <article v-for="(source, index) in report.sources" :key="`${source.url}-${index}`" class="structured-source">
                    <div class="structured-source-heading"><span class="source-index">{{ String(index + 1).padStart(2, '0') }}</span><a :href="source.url" target="_blank" rel="noopener noreferrer">{{ source.title }} <span class="external-icon">↗</span></a></div>
                    <p>{{ source.summary || '暂无摘要' }}</p>
                    <small>对应问题：{{ source.research_question }}<span v-if="source.evidence_score"> · 证据 {{ source.evidence_score }}/5</span><span v-if="source.question_score"> · 匹配 {{ source.question_score }}/5</span></small>
                    <code>{{ source.url }}</code>
                  </article>
                </div>
              </section>
            </div>
            <footer class="report-footer"><span>知微 · 让研究更进一步</span><span>END OF REPORT</span></footer>
          </article>
        </section>

        <footer class="page-footer"><span>知微，与你一起把问题想清楚。</span><span>BUILT FOR THE CURIOUS <i>✳</i></span></footer>
      </div>
    </main>
  </div>
</template>

<style scoped>
.stage-list { grid-template-columns: repeat(4, minmax(0, 1fr)); }
.coverage-review-list { margin: 0 0 22px; padding: 14px 0 4px; border-bottom: 1px solid #edf0eb; }
.coverage-review-list > h3 { display: flex; align-items: center; gap: 8px; margin: 0 0 10px; font-size: 11px; }
.coverage-review-item { display: grid; grid-template-columns: auto 1fr; align-items: start; gap: 4px 10px; padding: 8px 0; border-top: 1px solid #f0f2ef; }
.coverage-review-item p { margin: 0; font-size: 9px; line-height: 1.6; color: #71786f; }
.coverage-review-item small { grid-column: 2; color: #a45e50; font-size: 8px; line-height: 1.5; }
.coverage-score { white-space: nowrap; color: #55745d; font-family: var(--mono); font-size: 8px; }
.coverage-score.low { color: #a45e50; }
@media (max-width: 680px) {
  .stage-list { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
</style>
