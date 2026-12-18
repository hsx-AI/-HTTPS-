<script setup>
import { computed, nextTick, onMounted, ref, watch } from 'vue'
import { api } from './api'
import PdfComparisonGroup from './PdfComparisonGroup.vue'

const props = defineProps({ source: String, project: String, group: String, company: { type: String, default: '' }, refreshKey: Number })
const emit = defineEmits(['imported', 'open-document', 'clear-company'])

const SELECTION_KEY = 'nqd-pdf-compare-batch-ids'
const importOpen = ref(false)
const token = ref('') // import-form only; never used as the sole gate for edit/delete
const busy = ref(false)
const notice = ref('')
const importError = ref('')
const excelFile = ref(null)
const excelPreview = ref(null)
const pdfJobs = ref([]) // { id, file, name, status, error, preview, busy }
const batches = ref([])
const selectedIds = ref([])
const appliedIds = ref([])
const editor = ref(null) // { mode: 'view'|'edit', batch, rows, total, page }
const editSessionToken = ref('') // memory-only for current edit session; cleared on close
const editorBusy = ref(false)
const editorError = ref('')
const editorNotice = ref('')
const authDialog = ref(null) // { purpose: 'edit'|'delete', batch, password, error, busy }
const authDialogEl = ref(null)
const authPasswordEl = ref(null)
const addDialog = ref(null) // { values, error, busy }
const addDialogEl = ref(null)
const isEditMode = computed(() => editor.value?.mode === 'edit')
const isViewMode = computed(() => editor.value?.mode === 'view')
const comparison = ref({ hasPdf: false, batch: null, sections: {}, selectedBatches: [], message: '' })
const compareQuery = ref('')
const compareLoading = ref(false)
const compareError = ref('')
const SECTION_PAGE_SIZE = 10
const PDF_HEADERS = ['序号', '质量计划名称', '文件编号', '厂内编号', '质保分级', '版本号', '发布日期', '实际提交日期', '审批/实施状态', '批准函号', '负责单位']
const sectionPages = ref({ oneToMany: 1, otherMatched: 1, mineOnly: 1, ownerOnly: 1, review: 1 })
const section = key => comparison.value.sections?.[key] || { total: 0, groups: [], page: 1, pageSize: SECTION_PAGE_SIZE, pageCount: 1 }
const sectionPageCount = key => {
  const sec = section(key)
  if (sec.pageCount) return sec.pageCount
  const size = sec.pageSize || SECTION_PAGE_SIZE
  return Math.max(1, Math.ceil((sec.total || 0) / size) || 1)
}
const selectedLabels = computed(() => {
  const map = new Map(batches.value.map(b => [b.batchId, b.filename]))
  return appliedIds.value.map(id => map.get(id) || `#${id}`)
})

function syncSectionPagesFromComparison(data) {
  const sections = data?.sections || {}
  const next = { ...sectionPages.value }
  let changed = false
  for (const key of Object.keys(next)) {
    const sec = sections[key]
    if (!sec) continue
    const page = Math.max(1, Number(sec.page) || 1)
    if (next[key] !== page) {
      next[key] = page
      changed = true
    }
  }
  if (changed) sectionPages.value = next
}

function readStoredSelection() {
  try {
    const raw = localStorage.getItem(SELECTION_KEY)
    if (!raw) return null
    const parsed = JSON.parse(raw)
    return Array.isArray(parsed) ? parsed.map(Number).filter(Number.isFinite) : null
  } catch {
    return null
  }
}
function writeStoredSelection(ids) {
  localStorage.setItem(SELECTION_KEY, JSON.stringify(ids.map(Number)))
}

async function loadBatches({ preferLatestIfEmpty = false } = {}) {
  const data = await api.listPdfBatches()
  batches.value = data.batches || []
  const valid = new Set(batches.value.map(b => b.batchId))
  let stored = readStoredSelection()
  if (stored === null && preferLatestIfEmpty && batches.value.length) {
    stored = [batches.value[0].batchId]
    writeStoredSelection(stored)
  }
  selectedIds.value = (stored || []).filter(id => valid.has(id))
  if (stored && stored.length !== selectedIds.value.length) writeStoredSelection(selectedIds.value)
  appliedIds.value = [...selectedIds.value]
}

let compareSequence = 0
async function loadComparison() {
  const id = ++compareSequence
  compareLoading.value = true
  compareError.value = ''
  try {
    const pages = sectionPages.value
    const params = {
      q: compareQuery.value,
      oneToManyPage: pages.oneToMany,
      otherMatchedPage: pages.otherMatched,
      mineOnlyPage: pages.mineOnly,
      ownerOnlyPage: pages.ownerOnly,
      reviewPage: pages.review,
      pageSize: SECTION_PAGE_SIZE,
      batchIds: appliedIds.value.join(','),
    }
    const data = await api.comparePdfSections(params)
    if (id === compareSequence) {
      comparison.value = data
      syncSectionPagesFromComparison(data)
    }
  } catch (err) {
    if (id === compareSequence) compareError.value = err.message
  } finally {
    if (id === compareSequence) compareLoading.value = false
  }
}

function applySelection() {
  appliedIds.value = [...selectedIds.value]
  writeStoredSelection(selectedIds.value)
  sectionPages.value = { oneToMany: 1, otherMatched: 1, mineOnly: 1, ownerOnly: 1, review: 1 }
  loadComparison()
}
function toggleBatch(id) {
  const set = new Set(selectedIds.value)
  if (set.has(id)) set.delete(id)
  else set.add(id)
  selectedIds.value = [...set]
}
function selectAllBatches() {
  selectedIds.value = batches.value.map(b => b.batchId)
}
function clearSelection() {
  selectedIds.value = []
}

watch(() => props.refreshKey, async () => {
  await loadBatches({ preferLatestIfEmpty: true })
  await loadComparison()
}, { immediate: true })
watch(compareQuery, () => {
  sectionPages.value = { oneToMany: 1, otherMatched: 1, mineOnly: 1, ownerOnly: 1, review: 1 }
  loadComparison()
})
function changeSectionPage(key, delta) {
  goSectionPage(key, sectionPages.value[key] + delta)
}

function goSectionPage(key, page) {
  const maxPage = sectionPageCount(key)
  const next = Math.min(maxPage, Math.max(1, Number(page) || 1))
  if (next === sectionPages.value[key]) return
  sectionPages.value = { ...sectionPages.value, [key]: next }
  loadComparison()
}

/** Compact numeric pager: 1 2 3 4 5 … N or 1 … 18 19 20 21 22 … N */
function sectionPageItems(key) {
  const total = sectionPageCount(key)
  const current = Math.min(total, Math.max(1, sectionPages.value[key] || 1))
  if (total <= 7) return Array.from({ length: total }, (_, i) => i + 1)
  const picked = new Set([1, total, current])
  for (let d = 1; d <= 2; d += 1) {
    picked.add(current - d)
    picked.add(current + d)
  }
  if (current <= 4) {
    for (let p = 1; p <= 5; p += 1) picked.add(p)
  }
  if (current >= total - 3) {
    for (let p = total - 4; p <= total; p += 1) picked.add(p)
  }
  const sorted = [...picked].filter(p => p >= 1 && p <= total).sort((a, b) => a - b)
  const items = []
  let prev = 0
  for (const p of sorted) {
    if (prev && p - prev > 1) items.push('…')
    items.push(p)
    prev = p
  }
  return items
}

function toggleImport() {
  importOpen.value = !importOpen.value
  if (!importOpen.value) {
    excelFile.value = null
    excelPreview.value = null
    pdfJobs.value = []
    importError.value = ''
  }
}

function onFilesChosen(event) {
  const files = [...(event.target.files || [])]
  event.target.value = ''
  importError.value = ''
  excelFile.value = null
  excelPreview.value = null
  const pdfs = files.filter(f => f.name.toLowerCase().endsWith('.pdf'))
  const others = files.filter(f => !f.name.toLowerCase().endsWith('.pdf'))
  if (others.length > 1 || (others.length && pdfs.length)) {
    importError.value = '请将 PDF 与 Excel/CSV 分开导入；一次可多选多个 PDF。'
    return
  }
  if (others.length === 1) {
    excelFile.value = others[0]
    pdfJobs.value = []
    return
  }
  pdfJobs.value = pdfs.map((file, index) => ({
    id: `${Date.now()}-${index}-${file.name}`,
    file,
    name: file.name,
    status: 'pending',
    error: '',
    preview: null,
    busy: false,
  }))
}

async function previewExcel(sheet = '') {
  if (!excelFile.value || !token.value) {
    importError.value = '请选择清单文件并输入导入口令'
    return
  }
  busy.value = true
  importError.value = ''
  try {
    excelPreview.value = await api.previewCatalog(excelFile.value, token.value, sheet, props.source)
  } catch (err) {
    excelPreview.value = null
    importError.value = err.message
  } finally {
    busy.value = false
  }
}

async function previewPdfJob(job) {
  if (!token.value) {
    job.error = '请输入维护口令'
    return
  }
  job.busy = true
  job.error = ''
  job.status = 'recognizing'
  try {
    const preview = await api.previewPdfCatalog(job.file, token.value)
    // Editable copy of values for user corrections before commit.
    job.preview = {
      ...preview,
      rows: preview.rows.map(row => ({
        page: row.page,
        tableRow: row.tableRow,
        values: [...row.values],
      })),
    }
    job.status = 'ready'
  } catch (err) {
    job.preview = null
    job.status = 'error'
    job.error = err.message
  } finally {
    job.busy = false
  }
}

async function previewAllPdfs() {
  for (const job of pdfJobs.value) {
    if (job.status !== 'ready') await previewPdfJob(job)
  }
}

async function commitExcel() {
  busy.value = true
  importError.value = ''
  try {
    const data = await api.importCatalog({
      source: props.source,
      rows: excelPreview.value.rows,
      mapping: excelPreview.value.mapping,
      filename: excelFile.value.name,
    }, token.value)
    notice.value = `导入完成：新增 ${data.inserted} 条，更新 ${data.updated} 条。`
    emit('imported')
    excelPreview.value = null
  } catch (err) {
    importError.value = err.message
  } finally {
    busy.value = false
  }
}

async function commitPdfJob(job) {
  if (!job.preview) return
  job.busy = true
  job.error = ''
  try {
    const data = await api.commitPdfCatalog({
      filename: job.name,
      headers: job.preview.headers,
      rows: job.preview.rows,
      matchedPages: job.preview.matchedPages,
      totalPages: job.preview.totalPages,
    }, token.value)
    // Collapse only this job's editable preview after success; keep failed/pending jobs.
    pdfJobs.value = pdfJobs.value.filter(item => item.id !== job.id)
    notice.value = `已保存「${data.filename}」：${data.rowCount} 行。可在下方已导入清单中勾选对比，或继续上传其他 PDF。`
    importError.value = ''
    await loadBatches()
    // Keep existing selection; do not auto-switch.
    await loadComparison()
  } catch (err) {
    job.status = 'error'
    job.error = err.message
    // Keep preview + edits so the user can fix and retry.
  } finally {
    job.busy = false
  }
}

async function commitAllReadyPdfs() {
  for (const job of pdfJobs.value.filter(j => j.status === 'ready' && j.preview)) {
    await commitPdfJob(job)
  }
}

function clearEditSessionToken() {
  editSessionToken.value = ''
}

function closeEditor() {
  clearEditSessionToken()
  editor.value = null
  editorError.value = ''
  editorNotice.value = ''
  addDialog.value = null
}

async function loadBatchPanel(batchId, mode) {
  editorError.value = ''
  editorNotice.value = ''
  editorBusy.value = true
  try {
    const data = await api.getPdfBatch(batchId, { page: 1, pageSize: 500 })
    editor.value = {
      mode,
      batch: data.batch,
      rows: data.rows.map(row => ({
        ...row,
        values: [...row.values],
        editing: false,
        draft: null,
      })),
      total: data.total,
      page: 1,
    }
  } catch (err) {
    editorError.value = err.message
    editor.value = null
    if (mode === 'edit') clearEditSessionToken()
  } finally {
    editorBusy.value = false
  }
}

async function openViewer(batchId) {
  clearEditSessionToken()
  await loadBatchPanel(batchId, 'view')
}

function openAuthDialog(purpose, batch) {
  authDialog.value = { purpose, batch, password: '', error: '', busy: false }
  nextTick(() => {
    authDialogEl.value?.showModal?.()
    authPasswordEl.value?.focus?.()
  })
}

function closeAuthDialog() {
  if (authDialog.value?.busy) return
  authDialogEl.value?.close?.()
  if (authDialog.value) authDialog.value.password = ''
  authDialog.value = null
}

async function submitAuthDialog() {
  if (!authDialog.value || authDialog.value.busy) return
  const password = (authDialog.value.password || '').trim()
  if (!password) {
    authDialog.value.error = '请输入维护密码'
    return
  }
  authDialog.value.busy = true
  authDialog.value.error = ''
  try {
    await api.verifyCatalogAuth(password)
    const { purpose, batch } = authDialog.value
    authDialog.value.password = ''
    authDialogEl.value?.close?.()
    authDialog.value = null
    if (purpose === 'edit') {
      editSessionToken.value = password
      await loadBatchPanel(batch.batchId, 'edit')
    } else if (purpose === 'delete') {
      await performDeleteBatch(batch, password)
    }
  } catch (err) {
    authDialog.value.error = err.message || '维护密码不正确'
    authDialog.value.password = ''
    await nextTick()
    authPasswordEl.value?.focus?.()
  } finally {
    if (authDialog.value) authDialog.value.busy = false
  }
}

function requestEdit(batch) {
  openAuthDialog('edit', batch)
}

function requestDelete(batch) {
  openAuthDialog('delete', batch)
}

function startEditRow(row) {
  if (!isEditMode.value) return
  row.editing = true
  row.draft = [...row.values]
}

function cancelEditRow(row) {
  row.editing = false
  row.draft = null
}

function openAddDialog() {
  if (!isEditMode.value || !editor.value) return
  editorError.value = ''
  addDialog.value = {
    values: Array(PDF_HEADERS.length).fill(''),
    error: '',
    busy: false,
  }
  nextTick(() => addDialogEl.value?.showModal?.())
}

function addDialogDirty() {
  return Boolean(addDialog.value?.values?.some(cell => String(cell || '').trim()))
}

function closeAddDialog({ force = false } = {}) {
  if (!addDialog.value) return
  if (addDialog.value.busy) return
  if (!force && addDialogDirty() && !window.confirm('有未保存内容，确定放弃新增？')) return
  addDialogEl.value?.close?.()
  addDialog.value = null
}

async function saveAddDialog() {
  if (!addDialog.value || addDialog.value.busy || !editor.value) return
  if (!editSessionToken.value) {
    addDialog.value.error = '编辑会话已失效，请重新验证维护密码'
    return
  }
  addDialog.value.busy = true
  addDialog.value.error = ''
  try {
    const result = await api.addPdfBatchRow(editor.value.batch.batchId, addDialog.value.values, editSessionToken.value)
    addDialogEl.value?.close?.()
    addDialog.value = null
    await reloadEditorRows()
    await refreshAfterRowChange(`已新增第 ${result.rowIndex} 行`)
  } catch (err) {
    addDialog.value.error = err.message
  } finally {
    if (addDialog.value) addDialog.value.busy = false
  }
}

async function reloadEditorRows() {
  if (!editor.value) return
  const mode = editor.value.mode
  const batchId = editor.value.batch.batchId
  const data = await api.getPdfBatch(batchId, { page: 1, pageSize: 500 })
  editor.value = {
    mode,
    batch: data.batch,
    rows: data.rows.map(row => ({
      ...row,
      values: [...row.values],
      editing: false,
      draft: null,
    })),
    total: data.total,
    page: 1,
  }
}

async function refreshAfterRowChange(noticeText) {
  editorNotice.value = noticeText
  await loadBatches()
  if (!editor.value) return
  const batch = batches.value.find(item => item.batchId === editor.value.batch.batchId)
  if (batch) {
    editor.value.batch = { ...editor.value.batch, ...batch }
    editor.value.total = batch.rowCount
  }
  if (appliedIds.value.includes(editor.value.batch.batchId)) {
    await loadComparison()
    editorNotice.value = `${noticeText}；对比结果已刷新`
  } else {
    editorNotice.value = `${noticeText}；该清单未参与当前对比，请勾选后点击“开始对比 / 更新对比”`
  }
}

async function saveEditRow(row) {
  if (!isEditMode.value) return
  if (!editSessionToken.value) {
    editorError.value = '编辑会话已失效，请重新点击「编辑/新增」验证维护密码'
    return
  }
  editorBusy.value = true
  editorError.value = ''
  try {
    const result = await api.updatePdfBatchRow(editor.value.batch.batchId, row.rowIndex, row.draft, editSessionToken.value)
    row.values = [...result.values]
    row.page = result.page ?? row.page
    row.tableRow = result.tableRow ?? row.tableRow
    row.manual = Boolean(result.manual)
    row.editing = false
    row.draft = null
    await refreshAfterRowChange(`已保存第 ${row.rowIndex} 行`)
  } catch (err) {
    editorError.value = err.message
  } finally {
    editorBusy.value = false
  }
}

async function performDeleteBatch(batch, password) {
  const ok = window.confirm(`确认删除整份清单？\n文件：${batch.filename}\n行数：${batch.rowCount}\n导入时间：${batch.importedAt}`)
  if (!ok) return
  busy.value = true
  importError.value = ''
  try {
    await api.deletePdfBatch(batch.batchId, password)
    notice.value = `已删除「${batch.filename}」`
    if (editor.value?.batch?.batchId === batch.batchId) closeEditor()
    selectedIds.value = selectedIds.value.filter(id => id !== batch.batchId)
    writeStoredSelection(selectedIds.value)
    appliedIds.value = appliedIds.value.filter(id => id !== batch.batchId)
    await loadBatches()
    await loadComparison()
  } catch (err) {
    importError.value = err.message
  } finally {
    busy.value = false
  }
}

function deleteBatch(batch) {
  requestDelete(batch)
}

function downloadTemplate() {
  const blob = new Blob(['\ufeff计划名称,文件编号,内部编号,所属项目,适用机组号,制造单位,计划完成时间,最近审批时间,数据平台\r\n'], { type: 'text/csv;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = '质量计划清单模板.csv'
  link.click()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}
function exportRows() {
  window.location.href = api.catalogExportUrl({ source: props.source, project: props.project, group: props.group, company: props.company })
}
defineExpose({ exportRows })
onMounted(() => {})
</script>

<template>
  <section class="panel page-panel catalog-intro">
    <div class="panel-heading">
      <div>
        <h2>质量计划清单与执行对比</h2>
        <p>管理多份 PDF 清单，勾选后与 AE、广核记录对比。</p>
      </div>
      <div class="toolbar-actions">
        <button class="ghost-button" @click="downloadTemplate">下载表头模板</button>
        <button class="primary-button" :disabled="busy" @click="toggleImport">{{ importOpen ? '取消导入' : '导入清单' }}</button>
      </div>
    </div>
    <p class="help-text">PDF 按 11 列表格结构识别（允许表头文字差异）；可多选多份 PDF，分别预览纠错后确认导入。Excel/CSV 仍可导入，但不参与下方 PDF 对比。勾选状态保存在本浏览器。</p>
    <p v-if="props.company" class="filter-summary">当前供方：{{ props.company }} <button class="text-button" @click="emit('clear-company')">清除供方筛选</button></p>
    <div v-if="notice" class="success-banner" role="status">{{ notice }}</div>
    <div v-if="importError" class="error-banner" role="alert">{{ importError }}</div>

    <div v-if="importOpen" class="import-form">
      <div class="import-controls">
        <label>清单文件（可多选 PDF；或单个 Excel/CSV）
          <input type="file" accept=".pdf,.xlsx,.xls,.csv" multiple :disabled="busy" @change="onFilesChosen" />
        </label>
        <label>维护密码
          <input v-model="token" type="password" autocomplete="off" placeholder="向平台管理员获取" :disabled="busy" />
        </label>
        <button v-if="excelFile" class="primary-button" :disabled="busy || !token" @click="previewExcel()">查看表格并对应列</button>
        <button v-if="pdfJobs.length" class="primary-button" :disabled="busy || !token || pdfJobs.some(j => j.busy)" @click="previewAllPdfs">识别全部 PDF</button>
        <button v-if="pdfJobs.some(j => j.status === 'ready')" class="primary-button" :disabled="busy || !token" @click="commitAllReadyPdfs">确认导入全部成功项</button>
      </div>

      <div v-if="excelPreview">
        <label v-if="excelPreview.sheets.length > 1" class="filter-control sheet-select">工作表
          <select :value="excelPreview.sheet" :disabled="busy" @change="previewExcel($event.target.value)">
            <option v-for="sheet in excelPreview.sheets" :key="sheet">{{ sheet }}</option>
          </select>
        </label>
        <p class="help-text">表头在第 {{ excelPreview.headerRow }} 行，共 {{ excelPreview.rows.length }} 条。</p>
        <div class="mapping-grid">
          <label v-for="field in excelPreview.fields" :key="field.key">{{ field.label }}{{ field.key === 'name' ? ' *' : '' }}
            <select v-model="excelPreview.mapping[field.key]" :disabled="busy">
              <option :value="-1">不在表格中</option>
              <option v-for="(header, i) in excelPreview.headers" :value="i" :key="i">{{ header }}（第 {{ i + 1 }} 列）</option>
            </select>
          </label>
        </div>
        <button class="primary-button import-submit" :disabled="busy || excelPreview.mapping.name < 0" @click="commitExcel">确认导入 {{ excelPreview.rows.length }} 条</button>
      </div>

      <div v-for="job in pdfJobs" :key="job.id" class="pdf-job-card">
        <div class="panel-heading plans-heading">
          <div>
            <h3>{{ job.name }}</h3>
            <p>
              状态：{{ job.status === 'ready' ? '已识别，可纠错后导入' : job.status === 'imported' ? '已导入' : job.status === 'error' ? '识别/导入失败' : job.status === 'recognizing' ? '识别中…' : '待识别' }}
            </p>
          </div>
          <div class="toolbar-actions">
            <button class="ghost-button" :disabled="job.busy || !token" @click="previewPdfJob(job)">{{ job.preview ? '重新识别' : '识别' }}</button>
            <button class="primary-button" :disabled="job.busy || job.status !== 'ready' || !token" @click="commitPdfJob(job)">确认导入</button>
          </div>
        </div>
        <div v-if="job.error" class="error-banner" role="alert">{{ job.error }}</div>
        <div v-if="job.preview">
          <p class="help-text">识别到 {{ job.preview.matchedPageCount }} / {{ job.preview.totalPages }} 页，共 {{ job.preview.rowCount }} 条。可直接改单元格后再确认导入（不会重新解析 PDF）。</p>
          <div v-if="job.preview.columnOrderWarnings?.length" class="warning-banner" role="alert">
            <strong>列顺序核对提示：</strong>
            <ul class="warning-list">
              <li v-for="(item, wIdx) in job.preview.columnOrderWarnings" :key="wIdx">{{ item.message }}</li>
            </ul>
          </div>
          <div class="table-scroll pdf-preview-scroll" tabindex="0">
            <table class="dense-table pdf-full-table">
              <thead><tr><th v-for="(header, hIdx) in job.preview.headers" :key="header" :class="{ 'pdf-code-col': hIdx === 2 }">{{ header }}</th></tr></thead>
              <tbody>
                <tr v-for="(row, i) in job.preview.rows" :key="i" :title="row.page ? `第 ${row.page} 页 第 ${row.tableRow} 行` : ''">
                  <td v-for="(cell, j) in row.values" :key="j" :class="{ 'pdf-code-col': j === 2 }">
                    <input v-model="row.values[j]" class="cell-edit" />
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>
      </div>
    </div>
  </section>

  <section class="panel page-panel catalog-stack-item">
    <div class="panel-heading plans-heading">
      <div>
        <h2>已导入清单</h2>
        <p>共 {{ batches.length }} 份。勾选后点击“开始对比 / 更新对比”。</p>
      </div>
      <div class="toolbar-actions">
        <button class="ghost-button" @click="selectAllBatches">全选</button>
        <button class="ghost-button" @click="clearSelection">清空勾选</button>
        <button class="primary-button" @click="applySelection">开始对比 / 更新对比</button>
      </div>
    </div>
    <p class="help-text">当前参与对比：{{ appliedIds.length ? selectedLabels.join('、') : '未选择任何清单' }}</p>
    <div class="table-scroll">
      <table class="dense-table catalog-batch-table">
        <thead>
          <tr><th>选择</th><th>PDF 文件名</th><th>导入时间</th><th>行数</th><th class="catalog-batch-actions-col">操作</th></tr>
        </thead>
        <tbody>
          <tr v-for="batch in batches" :key="batch.batchId">
            <td><input type="checkbox" :checked="selectedIds.includes(batch.batchId)" @change="toggleBatch(batch.batchId)" /></td>
            <td class="plan-name">{{ batch.filename }}</td>
            <td class="muted-cell">{{ batch.importedAt }}</td>
            <td class="muted-cell">{{ batch.rowCount }}</td>
            <td class="catalog-batch-actions-col">
              <div class="catalog-batch-actions">
                <button class="text-button" type="button" @click="openViewer(batch.batchId)">查看</button>
                <button class="text-button" type="button" @click="requestEdit(batch)">编辑/新增</button>
                <button class="text-button" type="button" @click="deleteBatch(batch)">删除</button>
              </div>
            </td>
          </tr>
          <tr v-if="!batches.length"><td colspan="5" class="empty-cell">还没有成功导入的 PDF 清单</td></tr>
        </tbody>
      </table>
    </div>
  </section>

  <section v-if="editor" class="panel page-panel catalog-stack-item">
    <div class="panel-heading plans-heading">
      <div>
        <h2>{{ isViewMode ? '查看清单' : '编辑/新增清单' }}：{{ editor.batch.filename }}</h2>
        <p>{{ editor.batch.importedAt }} · 共 {{ editor.total }} 行 · 批次 #{{ editor.batch.batchId }} · {{ isViewMode ? '只读' : '可编辑' }}</p>
      </div>
      <div class="catalog-editor-toolbar">
        <button v-if="isEditMode" class="primary-button catalog-add-row-btn" type="button" :disabled="editorBusy || !!addDialog" @click="openAddDialog">新增一条</button>
        <button class="ghost-button" type="button" :disabled="editorBusy" @click="closeEditor">关闭</button>
      </div>
    </div>
    <p class="help-text">
      <template v-if="isViewMode">只读浏览当前清单内容，无需维护密码。如需修改请点击「编辑/新增」并验证维护密码。</template>
      <template v-else>已通过维护密码验证。可编辑已有行或「新增一条」；手工新增行无 PDF 页码。保存后若该清单正在参与对比，将自动刷新对比结果。</template>
    </p>
    <div v-if="editorError" class="error-banner" role="alert">{{ editorError }}</div>
    <div v-if="editorNotice" class="success-banner" role="status">{{ editorNotice }}</div>
    <p v-if="!editor.rows.length" class="catalog-editor-empty">{{ isEditMode ? '暂无记录，可点击右上角「新增一条」。' : '暂无记录' }}</p>
    <div class="table-scroll pdf-preview-scroll">
      <table class="dense-table pdf-full-table">
        <thead>
          <tr>
            <th v-for="(header, hIdx) in PDF_HEADERS" :key="header" :class="{ 'pdf-code-col': hIdx === 2 }">{{ header }}</th>
            <th v-if="isEditMode" class="catalog-row-actions-col">操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="row in editor.rows" :key="row.rowId">
            <td v-for="(cell, j) in (row.editing ? row.draft : row.values)" :key="`${row.rowId}-${j}`" :class="{ 'pdf-code-col': j === 2 }">
              <input v-if="isEditMode && row.editing" v-model="row.draft[j]" class="cell-edit" />
              <span v-else>{{ cell }}</span>
            </td>
            <td v-if="isEditMode" class="catalog-row-actions-col">
              <div class="catalog-row-actions">
                <template v-if="!row.editing">
                  <button class="text-button" :disabled="editorBusy" @click="startEditRow(row)">编辑</button>
                </template>
                <template v-else>
                  <button class="text-button" :disabled="editorBusy" @click="saveEditRow(row)">保存</button>
                  <button class="text-button" :disabled="editorBusy" @click="cancelEditRow(row)">取消</button>
                </template>
              </div>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </section>

  <dialog
    v-if="authDialog"
    ref="authDialogEl"
    class="panel catalog-modal catalog-auth-dialog"
    aria-labelledby="catalog-auth-title"
    @cancel.prevent="closeAuthDialog"
  >
    <h2 id="catalog-auth-title">{{ authDialog.purpose === 'delete' ? '删除前验证维护密码' : '编辑前验证维护密码' }}</h2>
    <p class="help-text">清单：{{ authDialog.batch.filename }}</p>
    <form class="catalog-auth-form" @submit.prevent="submitAuthDialog">
      <label>维护密码
        <input
          ref="authPasswordEl"
          v-model="authDialog.password"
          type="password"
          autocomplete="off"
          placeholder="向平台管理员获取"
          :disabled="authDialog.busy"
        />
      </label>
      <p v-if="authDialog.error" class="error-banner" role="alert">{{ authDialog.error }}</p>
      <div class="toolbar-actions catalog-modal-actions">
        <button class="ghost-button" type="button" :disabled="authDialog.busy" @click="closeAuthDialog">取消</button>
        <button class="primary-button" type="submit" :disabled="authDialog.busy">{{ authDialog.busy ? '验证中…' : '确认' }}</button>
      </div>
    </form>
  </dialog>

  <dialog
    v-if="addDialog"
    ref="addDialogEl"
    class="panel catalog-modal catalog-add-dialog"
    aria-labelledby="catalog-add-title"
    @cancel.prevent="closeAddDialog()"
  >
    <h2 id="catalog-add-title">新增一条记录</h2>
    <p class="help-text">写入当前清单「{{ editor?.batch?.filename }}」，无需重新上传 PDF。</p>
    <div class="catalog-add-fields">
      <label v-for="(header, index) in PDF_HEADERS" :key="header">{{ header }}
        <input v-model="addDialog.values[index]" class="cell-edit" :disabled="addDialog.busy" />
      </label>
    </div>
    <p v-if="addDialog.error" class="error-banner" role="alert">{{ addDialog.error }}</p>
    <div class="toolbar-actions catalog-modal-actions">
      <button class="ghost-button" type="button" :disabled="addDialog.busy" @click="closeAddDialog()">取消</button>
      <button class="primary-button" type="button" :disabled="addDialog.busy" @click="saveAddDialog">{{ addDialog.busy ? '保存中…' : '保存' }}</button>
    </div>
  </dialog>

  <article class="panel compare-bucket compare-bucket--one-to-many">
    <header class="compare-section-bar">
      <div class="compare-section-title">
        <span class="compare-section-index" aria-hidden="true">01</span>
        <div>
          <h2>我方一对一 / 我方一对多</h2>
          <p>我方一条质量计划，对应一条或多条 AE／广核记录。</p>
        </div>
      </div>
      <div class="compare-section-meta">
        <span class="compare-section-count">{{ section('oneToMany').total }} 组</span>
        <label class="search-control">文件编号<input v-model.trim="compareQuery" placeholder="按文件编号查找" /></label>
      </div>
    </header>
    <div class="compare-section-body">
      <div v-if="compareError" class="error-banner" role="alert">{{ compareError }}</div>
      <p v-if="compareLoading" class="help-text" role="status">正在读取计划对比…</p>
      <p v-if="!comparison.hasPdf && !compareLoading" class="help-text">{{ comparison.message || '请选择至少一份清单参与对比' }}</p>
      <div class="compare-groups">
        <PdfComparisonGroup v-for="group in section('oneToMany').groups" :key="group.key" :group="group" />
        <p v-if="comparison.hasPdf && !section('oneToMany').total" class="empty-cell">暂无记录</p>
      </div>
      <div v-if="section('oneToMany').total > 0" class="pager catalog-section-pager" role="navigation" aria-label="我方一对一 / 我方一对多分页">
        <span class="catalog-pager-total">共 {{ section('oneToMany').total }} 组</span>
        <div class="catalog-page-nav">
          <button class="ghost-button catalog-page-nav-btn" type="button" :disabled="sectionPages.oneToMany <= 1 || compareLoading" @click="changeSectionPage('oneToMany', -1)">上一页</button>
          <template v-for="(item, idx) in sectionPageItems('oneToMany')" :key="`oneToMany-${item}-${idx}`">
            <span v-if="item === '…'" class="catalog-page-ellipsis" aria-hidden="true">…</span>
            <button
              v-else
              class="catalog-page-num"
              type="button"
              :class="{ active: item === sectionPages.oneToMany }"
              :aria-current="item === sectionPages.oneToMany ? 'page' : undefined"
              :disabled="compareLoading"
              @click="goSectionPage('oneToMany', item)"
            >{{ item }}</button>
          </template>
          <button class="ghost-button catalog-page-nav-btn" type="button" :disabled="sectionPages.oneToMany >= sectionPageCount('oneToMany') || compareLoading" @click="changeSectionPage('oneToMany', 1)">下一页</button>
        </div>
      </div>
      <details v-if="section('otherMatched').total > 0" class="compare-extra">
        <summary>其他已匹配记录（{{ section('otherMatched').total }} 组）</summary>
        <div class="compare-groups">
          <PdfComparisonGroup v-for="group in section('otherMatched').groups" :key="group.key" :group="group" />
        </div>
      </details>
      <details class="compare-extra">
        <summary>待核对（{{ section('review').total }} 组）</summary>
        <p class="help-text">缺失或无法确认的文件编号保留原值，不归入单边结果。</p>
        <div class="compare-groups">
          <PdfComparisonGroup v-for="group in section('review').groups" :key="group.key" :group="group" />
          <p v-if="!section('review').total" class="empty-cell">暂无记录</p>
        </div>
      </details>
    </div>
  </article>

  <article class="panel compare-bucket compare-bucket--mine-only">
    <header class="compare-section-bar">
      <div class="compare-section-title">
        <span class="compare-section-index" aria-hidden="true">02</span>
        <div>
          <h2>仅我方有</h2>
        </div>
      </div>
      <span class="compare-section-count">{{ section('mineOnly').total }} 组</span>
    </header>
    <div class="compare-section-body">
      <div class="compare-groups">
        <PdfComparisonGroup v-for="group in section('mineOnly').groups" :key="group.key" :group="group" />
        <p v-if="!section('mineOnly').total" class="empty-cell">暂无记录</p>
      </div>
      <div v-if="section('mineOnly').total > 0" class="pager catalog-section-pager" role="navigation" aria-label="仅我方有分页">
        <span class="catalog-pager-total">共 {{ section('mineOnly').total }} 组</span>
        <div class="catalog-page-nav">
          <button class="ghost-button catalog-page-nav-btn" type="button" :disabled="sectionPages.mineOnly <= 1 || compareLoading" @click="changeSectionPage('mineOnly', -1)">上一页</button>
          <template v-for="(item, idx) in sectionPageItems('mineOnly')" :key="`mineOnly-${item}-${idx}`">
            <span v-if="item === '…'" class="catalog-page-ellipsis" aria-hidden="true">…</span>
            <button
              v-else
              class="catalog-page-num"
              type="button"
              :class="{ active: item === sectionPages.mineOnly }"
              :aria-current="item === sectionPages.mineOnly ? 'page' : undefined"
              :disabled="compareLoading"
              @click="goSectionPage('mineOnly', item)"
            >{{ item }}</button>
          </template>
          <button class="ghost-button catalog-page-nav-btn" type="button" :disabled="sectionPages.mineOnly >= sectionPageCount('mineOnly') || compareLoading" @click="changeSectionPage('mineOnly', 1)">下一页</button>
        </div>
      </div>
    </div>
  </article>

  <article class="panel compare-bucket compare-bucket--owner-only">
    <header class="compare-section-bar">
      <div class="compare-section-title">
        <span class="compare-section-index" aria-hidden="true">03</span>
        <div>
          <h2>仅业主有</h2>
        </div>
      </div>
      <span class="compare-section-count">{{ section('ownerOnly').total }} 组</span>
    </header>
    <div class="compare-section-body">
      <div class="compare-groups">
        <PdfComparisonGroup v-for="group in section('ownerOnly').groups" :key="group.key" :group="group" />
        <p v-if="!section('ownerOnly').total" class="empty-cell">暂无记录</p>
      </div>
      <div v-if="section('ownerOnly').total > 0" class="pager catalog-section-pager" role="navigation" aria-label="仅业主有分页">
        <span class="catalog-pager-total">共 {{ section('ownerOnly').total }} 组</span>
        <div class="catalog-page-nav">
          <button class="ghost-button catalog-page-nav-btn" type="button" :disabled="sectionPages.ownerOnly <= 1 || compareLoading" @click="changeSectionPage('ownerOnly', -1)">上一页</button>
          <template v-for="(item, idx) in sectionPageItems('ownerOnly')" :key="`ownerOnly-${item}-${idx}`">
            <span v-if="item === '…'" class="catalog-page-ellipsis" aria-hidden="true">…</span>
            <button
              v-else
              class="catalog-page-num"
              type="button"
              :class="{ active: item === sectionPages.ownerOnly }"
              :aria-current="item === sectionPages.ownerOnly ? 'page' : undefined"
              :disabled="compareLoading"
              @click="goSectionPage('ownerOnly', item)"
            >{{ item }}</button>
          </template>
          <button class="ghost-button catalog-page-nav-btn" type="button" :disabled="sectionPages.ownerOnly >= sectionPageCount('ownerOnly') || compareLoading" @click="changeSectionPage('ownerOnly', 1)">下一页</button>
        </div>
      </div>
    </div>
  </article>
</template>
