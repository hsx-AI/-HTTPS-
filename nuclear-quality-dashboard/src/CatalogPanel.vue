<script setup>
import { computed, onMounted, ref, watch } from 'vue'
import { api } from './api'
import PdfComparisonGroup from './PdfComparisonGroup.vue'

const props = defineProps({ source: String, project: String, group: String, company: { type: String, default: '' }, refreshKey: Number })
const emit = defineEmits(['imported', 'open-document', 'clear-company'])

const SELECTION_KEY = 'nqd-pdf-compare-batch-ids'
const importOpen = ref(false)
const token = ref('')
const busy = ref(false)
const notice = ref('')
const importError = ref('')
const excelFile = ref(null)
const excelPreview = ref(null)
const pdfJobs = ref([]) // { id, file, name, status, error, preview, busy }
const batches = ref([])
const selectedIds = ref([])
const appliedIds = ref([])
const editor = ref(null) // { batch, rows, total, page, dirty, draft }
const editorBusy = ref(false)
const editorError = ref('')
const editorNotice = ref('')
const comparison = ref({ hasPdf: false, batch: null, sections: {}, selectedBatches: [], message: '' })
const compareQuery = ref('')
const compareLoading = ref(false)
const compareError = ref('')
const sectionPages = ref({ oneToMany: 1, otherMatched: 1, mineOnly: 1, ownerOnly: 1, review: 1 })
const section = key => comparison.value.sections?.[key] || { total: 0, groups: [], page: 1, pageSize: 20 }
const selectedLabels = computed(() => {
  const map = new Map(batches.value.map(b => [b.batchId, b.filename]))
  return appliedIds.value.map(id => map.get(id) || `#${id}`)
})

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
      batchIds: appliedIds.value.join(','),
    }
    const data = await api.comparePdfSections(params)
    if (id === compareSequence) comparison.value = data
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
  sectionPages.value = { ...sectionPages.value, [key]: sectionPages.value[key] + delta }
  loadComparison()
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
    job.status = 'imported'
    notice.value = `已保存「${data.filename}」：${data.rowCount} 行。`
    await loadBatches()
    // Keep existing selection; do not auto-switch.
    await loadComparison()
  } catch (err) {
    job.status = 'error'
    job.error = err.message
  } finally {
    job.busy = false
  }
}

async function commitAllReadyPdfs() {
  for (const job of pdfJobs.value.filter(j => j.status === 'ready' && j.preview)) {
    await commitPdfJob(job)
  }
}

async function openEditor(batchId) {
  editorError.value = ''
  editorNotice.value = ''
  editorBusy.value = true
  try {
    const data = await api.getPdfBatch(batchId, { page: 1, pageSize: 500 })
    editor.value = {
      batch: data.batch,
      rows: data.rows.map(row => ({ ...row, values: [...row.values], editing: false, draft: null })),
      total: data.total,
      page: 1,
    }
  } catch (err) {
    editorError.value = err.message
    editor.value = null
  } finally {
    editorBusy.value = false
  }
}

function startEditRow(row) {
  row.editing = true
  row.draft = [...row.values]
}
function cancelEditRow(row) {
  row.editing = false
  row.draft = null
}
async function saveEditRow(row) {
  if (!token.value) {
    editorError.value = '请输入维护口令后再保存'
    return
  }
  editorBusy.value = true
  editorError.value = ''
  try {
    const result = await api.updatePdfBatchRow(editor.value.batch.batchId, row.rowIndex, row.draft, token.value)
    row.values = [...result.values]
    row.editing = false
    row.draft = null
    editorNotice.value = `已保存第 ${row.rowIndex} 行`
    if (appliedIds.value.includes(editor.value.batch.batchId)) await loadComparison()
  } catch (err) {
    editorError.value = err.message
  } finally {
    editorBusy.value = false
  }
}

async function deleteBatch(batch) {
  if (!token.value) {
    importError.value = '删除需要维护口令'
    return
  }
  const ok = window.confirm(`确认删除整份清单？\n文件：${batch.filename}\n行数：${batch.rowCount}\n导入时间：${batch.importedAt}`)
  if (!ok) return
  busy.value = true
  try {
    await api.deletePdfBatch(batch.batchId, token.value)
    notice.value = `已删除「${batch.filename}」`
    if (editor.value?.batch?.batchId === batch.batchId) editor.value = null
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
    <p class="help-text">PDF 按固定 11 列识别；可多选多份 PDF，分别预览纠错后确认导入。Excel/CSV 仍可导入，但不参与下方 PDF 对比。勾选状态保存在本浏览器。</p>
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
          <p class="help-text">识别到 {{ job.preview.matchedPageCount }} 页，共 {{ job.preview.rowCount }} 条。可直接改单元格后再确认导入（不会重新解析 PDF）。</p>
          <div class="table-scroll pdf-preview-scroll" tabindex="0">
            <table class="dense-table pdf-full-table">
              <thead><tr><th v-for="header in job.preview.headers" :key="header">{{ header }}</th></tr></thead>
              <tbody>
                <tr v-for="(row, i) in job.preview.rows" :key="i">
                  <td v-for="(cell, j) in row.values" :key="j">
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

  <section class="panel page-panel">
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
      <table class="dense-table">
        <thead>
          <tr><th>选择</th><th>PDF 文件名</th><th>导入时间</th><th>行数</th><th>操作</th></tr>
        </thead>
        <tbody>
          <tr v-for="batch in batches" :key="batch.batchId">
            <td><input type="checkbox" :checked="selectedIds.includes(batch.batchId)" @change="toggleBatch(batch.batchId)" /></td>
            <td class="plan-name">{{ batch.filename }}</td>
            <td class="muted-cell">{{ batch.importedAt }}</td>
            <td class="muted-cell">{{ batch.rowCount }}</td>
            <td>
              <button class="text-button" @click="openEditor(batch.batchId)">查看/编辑</button>
              <button class="text-button" @click="deleteBatch(batch)">删除</button>
            </td>
          </tr>
          <tr v-if="!batches.length"><td colspan="5" class="empty-cell">还没有成功导入的 PDF 清单</td></tr>
        </tbody>
      </table>
    </div>
  </section>

  <section v-if="editor" class="panel page-panel">
    <div class="panel-heading plans-heading">
      <div>
        <h2>编辑清单：{{ editor.batch.filename }}</h2>
        <p>{{ editor.batch.importedAt }} · 共 {{ editor.total }} 行 · 批次 #{{ editor.batch.batchId }}</p>
      </div>
      <button class="ghost-button" @click="editor = null">关闭</button>
    </div>
    <p class="help-text">维护口令仅保存在本页内存，用于保存行修改与删除。保存后若该清单正在参与对比，将自动刷新对比结果。</p>
    <div v-if="editorError" class="error-banner" role="alert">{{ editorError }}</div>
    <div v-if="editorNotice" class="success-banner" role="status">{{ editorNotice }}</div>
    <div class="table-scroll pdf-preview-scroll">
      <table class="dense-table pdf-full-table">
        <thead>
          <tr>
            <th v-for="header in (editor.rows[0] ? Array(11).fill(0).map((_, i) => ['序号','质量计划名称','文件编号','厂内编号','质保分级','版本号','发布日期','实际提交日期','审批/实施状态','批准函号','负责单位'][i]) : [])" :key="header">{{ header }}</th>
            <th>操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="row in editor.rows" :key="row.rowId">
            <td v-for="(cell, j) in (row.editing ? row.draft : row.values)" :key="`${row.rowId}-${j}`">
              <input v-if="row.editing" v-model="row.draft[j]" class="cell-edit" />
              <span v-else>{{ cell }}</span>
            </td>
            <td>
              <template v-if="!row.editing">
                <button class="text-button" :disabled="editorBusy" @click="startEditRow(row)">编辑</button>
              </template>
              <template v-else>
                <button class="text-button" :disabled="editorBusy" @click="saveEditRow(row)">保存</button>
                <button class="text-button" :disabled="editorBusy" @click="cancelEditRow(row)">取消</button>
              </template>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </section>

  <article class="panel page-panel compare-bucket">
    <div class="panel-heading plans-heading">
      <div>
        <h2>我方一对多 <span class="compare-count">{{ section('oneToMany').total }} 组</span></h2>
        <p>我方一条 PDF 清单，对应多条 AE／广核记录。</p>
      </div>
      <label class="search-control">文件编号<input v-model.trim="compareQuery" placeholder="按文件编号查找" /></label>
    </div>
    <div v-if="compareError" class="error-banner" role="alert">{{ compareError }}</div>
    <p v-if="compareLoading" class="help-text" role="status">正在读取计划对比…</p>
    <p v-if="!comparison.hasPdf && !compareLoading" class="help-text">{{ comparison.message || '请选择至少一份清单参与对比' }}</p>
    <div class="compare-groups">
      <PdfComparisonGroup v-for="group in section('oneToMany').groups" :key="group.key" :group="group" />
      <p v-if="comparison.hasPdf && !section('oneToMany').total" class="empty-cell">暂无记录</p>
    </div>
    <div v-if="section('oneToMany').total > 20" class="pager">
      <span>第 {{ section('oneToMany').page }} / {{ Math.ceil(section('oneToMany').total / 20) }} 页</span>
      <button class="ghost-button" :disabled="sectionPages.oneToMany <= 1 || compareLoading" @click="changeSectionPage('oneToMany', -1)">上一页</button>
      <button class="ghost-button" :disabled="sectionPages.oneToMany * 20 >= section('oneToMany').total || compareLoading" @click="changeSectionPage('oneToMany', 1)">下一页</button>
    </div>
    <details class="compare-extra">
      <summary>其他已匹配记录（{{ section('otherMatched').total }} 组）</summary>
      <div class="compare-groups">
        <PdfComparisonGroup v-for="group in section('otherMatched').groups" :key="group.key" :group="group" />
        <p v-if="!section('otherMatched').total" class="empty-cell">暂无记录</p>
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
  </article>

  <article class="panel page-panel compare-bucket">
    <div class="panel-heading plans-heading"><div><h2>仅我方有 <span class="compare-count">{{ section('mineOnly').total }} 组</span></h2></div></div>
    <div class="compare-groups">
      <PdfComparisonGroup v-for="group in section('mineOnly').groups" :key="group.key" :group="group" />
      <p v-if="!section('mineOnly').total" class="empty-cell">暂无记录</p>
    </div>
  </article>

  <article class="panel page-panel compare-bucket">
    <div class="panel-heading plans-heading"><div><h2>仅业主有 <span class="compare-count">{{ section('ownerOnly').total }} 组</span></h2></div></div>
    <div class="compare-groups">
      <PdfComparisonGroup v-for="group in section('ownerOnly').groups" :key="group.key" :group="group" />
      <p v-if="!section('ownerOnly').total" class="empty-cell">暂无记录</p>
    </div>
  </article>
</template>
