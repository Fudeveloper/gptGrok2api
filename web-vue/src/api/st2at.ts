import apiClient, { getAuthToken } from '@/api/client'

export interface St2atAccount {
  id: number
  email: string
  password: string
  totp_secret: string
  workspace_id: string
  session_token: string
  access_token: string
  id_token: string
  account_id: string
  plan_type: string
  expires_at: string
  status: string
  computed_status: 'active' | 'expiring' | 'expired' | 'pending' | 'error' | 'refreshing' | string
  remaining_seconds: number | null
  last_error: string
  assigned_node: string
  custom_proxy: string
  proxy_region: string
  auto_refresh: boolean
  synced_to_downstream: boolean
  has_session_token: boolean
  has_access_token: boolean
  has_session_json: boolean
  session_json?: string
  has_credentials: boolean
  last_login_at: string
  last_refresh_at: string
  created_at: string
  updated_at: string
}

export interface St2atProxyNode {
  name: string
  type: string
  alive: boolean
  delay: number | null
  selected: boolean
  cooling_down: boolean
  cooldown_remaining: number
  assigned_count: number
}

export interface St2atProxyListResponse {
  available: boolean
  controller_url: string
  proxy_url: string
  group: string
  selected: string
  total: number
  healthy: number
  nodes: St2atProxyNode[]
  error: string
}

export interface St2atOverview {
  accounts: {
    total: number
    active: number
    expiring: number
    expired: number
    pending: number
    error: number
    refreshing: number
  }
  proxies: {
    available: boolean
    group: string
    selected: string
    total: number
    healthy: number
    error: string
  }
  scheduler: {
    enabled: boolean
    running: boolean
    interval_sec: number
    refresh_before_min: number
    last_scan_at: string
    next_scan_at: string
  }
  backup: {
    enabled: boolean
    configured: boolean
    running: boolean
    last_backup_at: string
    next_backup_at: string
    last_status: string
    last_message: string
    last_filename: string
    last_size: number
    encrypt_enabled: boolean
  }
  pool_import_enabled: boolean
}

export interface St2atSettings {
  auto_refresh_enabled: boolean
  refresh_check_interval_sec: number
  refresh_before_expiry_min: number
  batch_concurrency: number
  fallback_relogin: boolean
  auto_sync_grok: boolean
  grok_api_url: string
  grok_api_token_configured: boolean
  proxy_strategy: 'least_used' | 'lowest_delay' | 'round_robin' | string
  max_proxy_retries: number
  scheduler?: St2atOverview['scheduler']
}

export interface St2atJob {
  id: string
  kind: string
  status: 'running' | 'completed'
  total: number
  done: number
  succeeded: number
  failed: number
  concurrency?: number
  active_emails?: string[]
  current_email: string
  started_at: string
  finished_at: string
}

export interface St2atLogItem {
  id: number
  account_id: number | null
  email: string
  action: string
  status: string
  proxy_used: string
  message: string
  created_at: string
}

export interface WebDAVConfig {
  enabled: boolean
  url: string
  username: string
  password_configured: boolean
  remote_dir: string
  verify_tls: boolean
  use_proxy: boolean
  encrypt_enabled: boolean
  encrypt_password_configured: boolean
  interval_min: number
  on_change_enabled: boolean
  skip_if_unchanged: boolean
  retention_count: number
  retention_days: number
  status: St2atOverview['backup']
}

export interface WebDAVTestResult {
  ok: boolean
  latency_ms: number
  steps: Array<{ name: string; label: string; ok: boolean; detail: string }>
  error: string
}

export interface RemoteBackupItem {
  filename: string
  size: number
  encrypted: boolean
  created_at: string
  last_modified: string
}

export interface LocalSnapshotItem {
  filename: string
  size: number
  created_at: string
}

export interface BackupManifest {
  app?: string
  created_at?: string
  encrypted: boolean
  integrity: string
  total_accounts: number
  active_accounts: number
  db_size: number
  db_sha256: string
}

export const st2atApi = {
  getOverview: () => apiClient.get<never, St2atOverview>('/api/st2at/overview'),

  listAccounts: (
    params: {
      search?: string
      status?: string
      sort_by?: string
      sort_order?: 'desc' | 'asc'
      imported_from?: string
      imported_to?: string
    } = {},
  ) => apiClient.get<never, { total: number; items: St2atAccount[] }>('/api/st2at/accounts', { params }),

  importAccounts: (payload: {
    text: string
    proxy_region?: string
    auto_refresh?: boolean
    auto_login?: boolean
  }) =>
    apiClient.post<
      never,
      { ok: boolean; created: number; updated: number; invalid: number; ids: number[]; job: St2atJob | null }
    >('/api/st2at/accounts/import', payload),

  importFromPool: () =>
    apiClient.post<never, { ok: boolean; fetched: number; created: number; updated: number }>(
      '/api/st2at/accounts/import-pool',
    ),

  updateAccount: (id: number, payload: Record<string, unknown>) =>
    apiClient.patch<never, { ok: boolean; account: St2atAccount }>(`/api/st2at/accounts/${id}`, payload),

  deleteAccount: (id: number) =>
    apiClient.delete<never, { ok: boolean }>(`/api/st2at/accounts/${id}`),

  batchDelete: (ids: number[]) =>
    apiClient.post<never, { ok: boolean; deleted: number }>('/api/st2at/accounts/batch-delete', { ids }),

  loginAccount: (id: number) =>
    apiClient.post<never, { ok: boolean; proxy_used?: string; error?: string; account?: St2atAccount }>(
      `/api/st2at/accounts/${id}/login`,
      {},
      { timeout: 180000 },
    ),

  refreshAccount: (id: number) =>
    apiClient.post<
      never,
      { ok: boolean; mode?: string; proxy_used?: string; error?: string; account?: St2atAccount }
    >(`/api/st2at/accounts/${id}/refresh`, {}, { timeout: 180000 }),

  syncAccount: (id: number) =>
    apiClient.post<never, { ok: boolean; message?: string; error?: string }>(
      `/api/st2at/accounts/${id}/sync`,
    ),

  refreshAll: (ids: number[] = []) =>
    apiClient.post<never, { ok: boolean; job: St2atJob | null; message?: string }>(
      '/api/st2at/accounts/refresh-all',
      { ids },
    ),

  loginPending: (ids: number[] = []) =>
    apiClient.post<never, { ok: boolean; job: St2atJob | null; message?: string }>(
      '/api/st2at/accounts/login-pending',
      { ids },
    ),

  getJob: (jobId: string) => apiClient.get<never, St2atJob>(`/api/st2at/jobs/${jobId}`),

  exportAccounts: (ids: number[] = []) =>
    apiClient.get<never, Array<Record<string, unknown>>>('/api/st2at/accounts/export', {
      params: ids.length ? { ids: ids.join(',') } : {},
    }),

  listProxies: () => apiClient.get<never, St2atProxyListResponse>('/api/st2at/proxies'),

  testProxies: () =>
    apiClient.post<never, { ok: boolean; tested: number; proxies: St2atProxyListResponse }>(
      '/api/st2at/proxies/test',
      {},
      { timeout: 60000 },
    ),

  rebalanceProxies: () =>
    apiClient.post<never, { ok: boolean; assigned: number; skipped_custom: number }>(
      '/api/st2at/proxies/rebalance',
    ),

  activateProxy: (node: string) =>
    apiClient.post<never, { ok: boolean; selected: string }>('/api/st2at/proxies/activate', { node }),

  clearProxyCooldowns: () =>
    apiClient.post<never, { ok: boolean }>('/api/st2at/proxies/clear-cooldowns'),

  getSettings: () => apiClient.get<never, St2atSettings>('/api/st2at/settings'),

  updateSettings: (payload: Record<string, unknown>) =>
    apiClient.put<never, St2atSettings>('/api/st2at/settings', payload),

  listLogs: (params: { limit?: number; action?: string } = {}) =>
    apiClient.get<never, { total: number; items: St2atLogItem[] }>('/api/st2at/logs', { params }),

  // WebDAV Backup & Restore
  getBackupConfig: () => apiClient.get<never, WebDAVConfig>('/api/st2at/backup/config'),

  updateBackupConfig: (payload: Record<string, unknown>) =>
    apiClient.put<never, WebDAVConfig>('/api/st2at/backup/config', payload),

  testBackup: (payload?: Record<string, unknown>) =>
    apiClient.post<never, WebDAVTestResult>('/api/st2at/backup/test', payload || {}, { timeout: 45000 }),

  runBackup: () =>
    apiClient.post<never, { ok: boolean; filename?: string; message?: string; error?: string }>(
      '/api/st2at/backup/run',
      {},
      { timeout: 120000 },
    ),

  listRemoteBackups: () =>
    apiClient.get<never, { configured: boolean; items: RemoteBackupItem[]; total: number; total_size: number; error: string }>(
      '/api/st2at/backup/remote',
    ),

  inspectRemoteBackup: (filename: string, password = '') =>
    apiClient.post<never, { ok: boolean; filename: string; size: number; manifest: BackupManifest }>(
      '/api/st2at/backup/remote/inspect',
      { filename, password },
      { timeout: 60000 },
    ),

  restoreRemoteBackup: (filename: string, password = '') =>
    apiClient.post<
      never,
      { ok: boolean; restored_accounts: number; pre_restore_snapshot: string; filename: string }
    >('/api/st2at/backup/remote/restore', { filename, password }, { timeout: 60000 }),

  deleteRemoteBackup: (filename: string) =>
    apiClient.delete<never, { ok: boolean }>(`/api/st2at/backup/remote/${encodeURIComponent(filename)}`),

  downloadRemoteBackupBlob: async (filename: string): Promise<Blob> => {
    const token = getAuthToken()
    const headers: Record<string, string> = {}
    if (token) headers.Authorization = `Bearer ${token}`
    const resp = await fetch(
      `/api/st2at/backup/remote/download?filename=${encodeURIComponent(filename)}`,
      { headers },
    )
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`)
    return resp.blob()
  },

  listSnapshots: () =>
    apiClient.get<never, { total: number; items: LocalSnapshotItem[] }>('/api/st2at/backup/snapshots'),

  createSnapshot: (label = 'manual') =>
    apiClient.post<never, { ok: boolean; snapshot: LocalSnapshotItem & { total_accounts: number } }>(
      '/api/st2at/backup/snapshots',
      { label },
    ),

  restoreSnapshot: (filename: string) =>
    apiClient.post<never, { ok: boolean; restored_accounts: number; pre_restore_snapshot: string }>(
      '/api/st2at/backup/snapshots/restore',
      { filename },
    ),

  deleteSnapshot: (filename: string) =>
    apiClient.delete<never, { ok: boolean }>(`/api/st2at/backup/snapshots/${encodeURIComponent(filename)}`),
}
