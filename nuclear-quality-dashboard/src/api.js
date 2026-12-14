async function decode(response) {
  if (!response.ok) {
    let message = `HTTP ${response.status}`
    try { const body = await response.json(); message = typeof body.detail === 'string' ? body.detail : JSON.stringify(body.detail || body) }
    catch { /* Keep the HTTP status if the server did not return JSON. */ }
    throw new Error(message)
  }
  return response.json()
}
function queryString(params = {}, keepEmpty = []) {
  const query = new URLSearchParams()
  Object.entries(params).forEach(([key, value]) => {
    if (value === undefined || value === null) return
    if (value === '' && !keepEmpty.includes(key)) return
    query.set(key, String(value))
  })
  return query.toString()
}
async function request(path, params = {}, keepEmpty = []) {
  return decode(await fetch(`/api${path}?${queryString(params, keepEmpty)}`))
}
export const api = {
  health: () => request('/health'), syncStatus: (params) => request('/sync/status', params), filters: (params) => request('/filters', params),
  overview: (params) => request('/overview', params),
  intranetDocMonitor: () => request('/intranet-doc-monitor'),
  intranetDocHealth: () => request('/intranet-doc-monitor/health'),
  activity: (params) => request('/activity', params), documents: (params) => request('/documents', params),
  trace: (params) => request('/trace', params), suppliers: (params) => request('/suppliers', params),
  governance: (params) => request('/governance', params), catalog: (params) => request('/catalog', params),
  verifyCatalogAuth: async (token) => decode(await fetch('/api/catalog/auth/verify', { method: 'POST', headers: { Authorization: `Bearer ${token}` } })),
  previewCatalog: async (file, token, sheet = '', source = '全部') => decode(await fetch(`/api/catalog/preview?${queryString({ filename: file.name, sheet, source })}`, { method: 'POST', headers: { Authorization: `Bearer ${token}` }, body: file })),
  saveNote: async (data, token) => decode(await fetch('/api/documents/note', { method: 'PUT', headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' }, body: JSON.stringify(data) })),
  importCatalog: async (data, token) => decode(await fetch(`/api/catalog/import?${queryString({source:data.source})}`, { method: 'POST', headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' }, body: JSON.stringify(data) })),
  previewPdfCatalog: async (file, token) => decode(await fetch('/api/catalog/pdf/preview', { method: 'POST', headers: { Authorization: `Bearer ${token}` }, body: file })),
  importPdfCatalog: async (file, token) => decode(await fetch(`/api/catalog/pdf/import?${queryString({filename:file.name})}`, { method: 'POST', headers: { Authorization: `Bearer ${token}` }, body: file })),
  commitPdfCatalog: async (payload, token) => decode(await fetch('/api/catalog/pdf/commit', { method: 'POST', headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' }, body: JSON.stringify(payload) })),
  listPdfBatches: () => request('/catalog/pdf/batches'),
  getPdfBatch: (batchId, params = {}) => request(`/catalog/pdf/batches/${batchId}`, params),
  addPdfBatchRow: async (batchId, values, token) => decode(await fetch(`/api/catalog/pdf/batches/${batchId}/rows`, { method: 'POST', headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' }, body: JSON.stringify({ values }) })),
  updatePdfBatchRow: async (batchId, rowIndex, values, token) => decode(await fetch(`/api/catalog/pdf/batches/${batchId}/rows/${rowIndex}`, { method: 'PUT', headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' }, body: JSON.stringify({ values }) })),
  deletePdfBatch: async (batchId, token) => decode(await fetch(`/api/catalog/pdf/batches/${batchId}`, { method: 'DELETE', headers: { Authorization: `Bearer ${token}` } })),
  latestPdfCatalog: (params) => request('/catalog/pdf/latest', params),
  comparePdfCatalog: (params) => request('/catalog/pdf/comparison', params, ['batchIds']),
  comparePdfSections: (params) => request('/catalog/pdf/comparison/sections', params, ['batchIds']),
  detail: (params) => request('/documents/detail', params),
  exportUrl: (params) => `/api/export?${queryString(params)}`,
  catalogExportUrl: (params) => `/api/catalog/export?${queryString(params)}`,
}
