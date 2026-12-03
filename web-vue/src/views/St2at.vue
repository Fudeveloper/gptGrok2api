<template>
  <div class="space-y-6">
    <!-- Top Overview Strip -->
    <div class="grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
      <div class="rounded-2xl border border-border bg-card p-4">
        <div class="flex items-center justify-between text-xs text-muted-foreground">
          <span>有效账号 / 总数</span>
          <MetaChip size="xs" :tone="validRate >= 80 ? 'success' : 'warning'" strong>{{ validRate }}%</MetaChip>
        </div>
        <div class="mt-2 flex items-baseline gap-1.5">
          <span class="text-2xl font-semibold text-foreground">{{ overview?.accounts.active ?? 0 }}</span>
          <span class="text-sm text-muted-foreground">/ {{ overview?.accounts.total ?? 0 }}</span>
        </div>
        <p class="mt-1 truncate text-xs text-muted-foreground">
          待登录 {{ overview?.accounts.pending ?? 0 }} · 即将过期 {{ overview?.accounts.expiring ?? 0 }} · 异常 {{ overview?.accounts.error ?? 0 }}
        </p>
      </div>

      <div class="rounded-2xl border border-border bg-card p-4">
        <div class="flex items-center justify-between text-xs text-muted-foreground">
          <span>Mihomo 代理池</span>
          <MetaChip size="xs" :tone="overview?.proxies.available ? 'success' : 'muted'">
            {{ overview?.proxies.group || 'REGISTER-ALL' }}
          </MetaChip>
        </div>
        <div class="mt-2 flex items-baseline gap-1.5">
          <span class="text-2xl font-semibold text-foreground">{{ overview?.proxies.healthy ?? 0 }}</span>
          <span class="text-sm text-muted-foreground">/ {{ overview?.proxies.total ?? 0 }} 健康</span>
        </div>
        <p class="mt-1 truncate text-xs text-muted-foreground">
          出口: {{ overview?.proxies.available ? (overview?.proxies.selected || '未选择') : '未连接 Mihomo（可使用自定义代理或直连）' }}
        </p>
      </div>

      <div class="rounded-2xl border border-border bg-card p-4">
        <div class="flex items-center justify-between text-xs text-muted-foreground">
          <span>自动刷新引擎</span>
          <label class="inline-flex cursor-pointer items-center gap-1.5 text-xs">
            <input
              type="checkbox"
              class="h-4 w-4 accent-emerald-600"
              :checked="overview?.scheduler.enabled ?? false"
              @change="quickToggleAutoRefresh(($event.target as HTMLInputElement).checked)"
            />
            <span>{{ overview?.scheduler.enabled ? '已开启' : '已暂停' }}</span>
          </label>
        </div>
        <div class="mt-2 text-lg font-semibold" :class="overview?.scheduler.enabled ? 'text-emerald-600 dark:text-emerald-400' : 'text-muted-foreground'">
          {{ overview?.scheduler.enabled ? '后台巡检中' : '自动续期已暂停' }}
        </div>
        <p class="mt-1 truncate text-xs text-muted-foreground">
          {{ overview?.scheduler.enabled ? `每 ${Math.round((overview?.scheduler.interval_sec || 300) / 60)} 分钟 · 下次 ${formatTime(overview?.scheduler.next_scan_at)}` : '开启后将自动续期 AT 并直写本机号池' }}
        </p>
      </div>

      <div
        class="cursor-pointer rounded-2xl border border-border bg-card p-4 transition-colors hover:border-foreground/30"
        @click="activeTab = 'backup'"
      >
        <div class="flex items-center justify-between text-xs text-muted-foreground">
          <span>WebDAV 云端备份</span>
          <MetaChip
            size="xs"
            :tone="!overview?.backup.configured ? 'muted' : overview?.backup.last_status === 'error' ? 'danger' : overview?.backup.enabled ? 'success' : 'warning'"
          >
            {{ !overview?.backup.configured ? '未配置' : overview?.backup.last_status === 'error' ? '异常' : overview?.backup.enabled ? (overview?.backup.encrypt_enabled ? '加密自动' : '自动') : '手动' }}
          </MetaChip>
        </div>
        <div class="mt-2 text-lg font-semibold text-foreground">
          {{ overview?.backup.last_backup_at ? formatTime(overview?.backup.last_backup_at) : '暂无备份' }}
        </div>
        <p class="mt-1 truncate text-xs text-muted-foreground">
          {{ overview?.backup.configured ? (overview?.backup.last_message || '点击进入备份与恢复管理') : '点击配置坚果云 / Nextcloud / Alist' }}
        </p>
      </div>
    </div>

    <!-- Main Workspace Panel -->
    <PagePanel class="space-y-5">
      <PanelHeader title="Token 自动续期与云备份" align="start">
        <template #copy>
          <p class="mt-1 text-xs text-muted-foreground">
            SQLite 持久化存储账密与 ST/AT，按账号自动分配 Mihomo 代理，后台自动续期 AT 并实时直写本机号池，支持 AES-256-GCM WebDAV 自动备份与安全恢复。
          </p>
        </template>
        <template #actions>
          <Button size="sm" variant="outline" :disabled="refreshingPage" @click="refreshAllData(true)">
            {{ refreshingPage ? '刷新中...' : '刷新视图' }}
          </Button>
          <Button size="sm" variant="primary" @click="openImportModal">
            + 导入账号
          </Button>
        </template>
      </PanelHeader>

      <ConsoleSegmentedTabs
        v-model="activeTab"
        :options="tabOptions"
        aria-label="ST2AT 功能视图"
        fit="content"
      />

      <!-- ═══════════════════ TAB 1: ACCOUNTS ═══════════════════ -->
      <div v-if="activeTab === 'accounts'" class="space-y-4">
        <div class="flex flex-wrap items-center justify-between gap-3">
          <div class="flex flex-wrap items-center gap-2">
            <input
              v-model="searchText"
              type="text"
              placeholder="搜索邮箱 / 节点 / Plan / 报错..."
              class="w-60 rounded-lg border border-border bg-background px-3 py-1.5 text-xs text-foreground outline-none focus:border-foreground/50"
              @input="loadAccounts"
            />
            <div class="flex flex-wrap gap-1">
              <button
                v-for="f in statusFilterOptions"
                :key="f.value"
                type="button"
                class="rounded-full border px-2.5 py-1 text-xs transition-colors"
                :class="statusFilter === f.value
                  ? 'border-foreground bg-foreground text-background font-medium'
                  : 'border-border bg-background text-muted-foreground hover:text-foreground'"
                @click="setStatusFilter(f.value)"
              >
                {{ f.label }}
              </button>
            </div>
          </div>

          <div class="flex flex-wrap items-center gap-2">
            <Button
              v-if="overview?.pool_import_enabled"
              size="xs"
              variant="outline"
              :disabled="importingPool"
              @click="importFromPool"
            >
              {{ importingPool ? '同步中...' : '从外部号池导入' }}
            </Button>
            <Button size="xs" variant="outline" @click="triggerRefreshAll">全部刷新 AT</Button>
            <Button size="xs" variant="outline" @click="triggerLoginPending">登录待处理</Button>
            <Button size="xs" variant="outline" @click="openExportModal(false)">导出 JSON</Button>
          </div>
        </div>

        <!-- Import Time Filter Bar -->
        <div class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-border/80 bg-muted/20 px-3 py-2 text-xs">
          <div class="flex flex-wrap items-center gap-2">
            <span class="text-muted-foreground">导入时间：</span>
            <div class="flex flex-wrap gap-1">
              <button
                v-for="p in importDatePresets"
                :key="p.value"
                type="button"
                class="rounded-full border px-2.5 py-0.5 text-xs transition-colors"
                :class="importPreset === p.value
                  ? 'border-foreground bg-foreground text-background font-medium'
                  : 'border-border bg-background text-muted-foreground hover:text-foreground'"
                @click="setImportPreset(p.value)"
              >
                {{ p.label }}
              </button>
            </div>
            <div class="flex flex-wrap items-center gap-1.5">
              <input
                v-model="importDateFrom"
                type="date"
                aria-label="导入开始日期"
                class="rounded-md border border-border bg-background px-2 py-0.5 text-xs text-foreground outline-none focus:border-foreground/50"
                @change="onCustomDateChange"
              />
              <span class="text-muted-foreground">至</span>
              <input
                v-model="importDateTo"
                type="date"
                aria-label="导入结束日期"
                class="rounded-md border border-border bg-background px-2 py-0.5 text-xs text-foreground outline-none focus:border-foreground/50"
                @change="onCustomDateChange"
              />
              <button
                v-if="importPreset !== 'all' || importDateFrom || importDateTo"
                type="button"
                class="rounded-md px-1.5 py-0.5 text-muted-foreground hover:bg-muted hover:text-foreground"
                @click="clearImportDateFilter"
              >
                清空
              </button>
            </div>
          </div>
          <span class="text-[11px] text-muted-foreground">
            当前显示 <strong class="text-foreground">{{ accounts.length }}</strong> 条
          </span>
        </div>

        <!-- Selection Bulk Bar -->
        <div
          v-if="selectedIds.length > 0"
          class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-blue-500/35 bg-blue-500/10 px-4 py-2.5 text-xs"
        >
          <span>已选中 <strong>{{ selectedIds.length }}</strong> 个账号</span>
          <div class="flex flex-wrap gap-2">
            <Button size="xs" variant="primary" @click="batchRun('refresh')">刷新选中 AT</Button>
            <Button size="xs" variant="outline" @click="batchRun('login')">重登选中</Button>
            <Button size="xs" variant="outline" @click="openExportModal(true)">导出选中</Button>
            <Button size="xs" variant="danger" @click="batchDelete">删除选中</Button>
            <Button size="xs" variant="ghost" @click="selectedIds = []">取消</Button>
          </div>
        </div>

        <!-- Active Batch Job Progress -->
        <div
          v-if="activeJob"
          class="rounded-xl border border-blue-500/35 bg-background p-4 text-xs"
        >
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div>
              <strong class="text-foreground">{{ jobTitle }}</strong>
              <span v-if="activeJob.concurrency" class="ml-2 rounded bg-muted px-1.5 py-0.5 text-[11px] text-muted-foreground">
                并发 {{ activeJob.concurrency }}
              </span>
              <span v-if="activeJob.current_email" class="ml-2 font-mono text-muted-foreground">
                正在处理: {{ activeJob.current_email }}
              </span>
            </div>
            <div class="flex items-center gap-3">
              <span class="text-emerald-600 dark:text-emerald-400">成功 {{ activeJob.succeeded }}</span>
              <span class="text-rose-600 dark:text-rose-400">失败 {{ activeJob.failed }}</span>
              <span class="text-muted-foreground">{{ activeJob.done }} / {{ activeJob.total }}</span>
              <Button
                v-if="activeJob.status === 'completed'"
                size="xs"
                variant="ghost"
                @click="activeJob = null"
              >
                关闭
              </Button>
            </div>
          </div>
          <div class="mt-2.5 h-1.5 overflow-hidden rounded-full bg-muted">
            <div
              class="h-full bg-emerald-500 transition-all duration-300"
              :style="{ width: `${activeJob.total ? Math.round((activeJob.done / activeJob.total) * 100) : 0}%` }"
            />
          </div>
        </div>

        <!-- Accounts Table -->
        <div class="overflow-x-auto rounded-xl border border-border">
          <table class="w-full border-collapse text-left text-xs">
            <thead>
              <tr class="border-b border-border bg-muted/40 text-muted-foreground">
                <th class="w-9 px-3 py-2.5">
                  <input
                    type="checkbox"
                    :checked="accounts.length > 0 && selectedIds.length === accounts.length"
                    @change="toggleSelectAll(($event.target as HTMLInputElement).checked)"
                  />
                </th>
                <th class="px-3 py-2.5 font-medium">账号信息</th>
                <th class="px-3 py-2.5 font-medium">状态 / AT 有效期</th>
                <th class="px-3 py-2.5 font-medium whitespace-nowrap">
                  <button
                    type="button"
                    class="inline-flex items-center gap-1 font-medium text-muted-foreground transition-colors hover:text-foreground"
                    title="点击切换按导入时间倒序/正序排列"
                    @click="toggleImportSort"
                  >
                    <span>导入时间</span>
                    <span class="text-[11px] text-foreground">{{ sortOrder === 'desc' ? '↓' : '↑' }}</span>
                  </button>
                </th>
                <th class="px-3 py-2.5 font-medium">分配代理节点</th>
                <th class="w-20 px-3 py-2.5 text-center font-medium">自动刷新</th>
                <th class="px-3 py-2.5 text-right font-medium">操作</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-border">
              <tr v-if="!accounts.length">
                <td colspan="7" class="px-4 py-12 text-center text-muted-foreground">
                  暂无符合条件的账号，点击右上角「+ 导入账号」即可导入并自动分配代理。
                </td>
              </tr>
              <tr v-for="acc in accounts" :key="acc.id" class="hover:bg-muted/20">
                <td class="px-3 py-3">
                  <input
                    type="checkbox"
                    :checked="selectedIds.includes(acc.id)"
                    @change="toggleSelectOne(acc.id, ($event.target as HTMLInputElement).checked)"
                  />
                </td>
                <td class="px-3 py-3">
                  <div class="flex flex-col gap-1">
                    <div class="flex flex-wrap items-center gap-1.5">
                      <button
                        type="button"
                        class="font-medium text-foreground hover:underline"
                        title="点击复制邮箱"
                        @click="copyText(acc.email, '邮箱')"
                      >
                        {{ acc.email }}
                      </button>
                      <MetaChip v-if="acc.plan_type" size="xs" tone="info">{{ acc.plan_type }}</MetaChip>
                    </div>
                    <div class="flex flex-wrap items-center gap-1">
                      <MetaChip size="xs" :tone="acc.has_session_token ? 'success' : 'muted'">
                        {{ acc.has_session_token ? 'ST就绪' : '无ST' }}
                      </MetaChip>
                      <MetaChip size="xs" :tone="acc.has_credentials ? 'success' : 'muted'">
                        {{ acc.has_credentials ? '账密+2FA' : '无账密' }}
                      </MetaChip>
                      <MetaChip size="xs" :tone="acc.has_session_json ? 'success' : 'muted'">
                        {{ acc.has_session_json ? 'Session JSON' : '无Session' }}
                      </MetaChip>
                      <MetaChip v-if="acc.synced_to_downstream" size="xs" tone="success">已入号池</MetaChip>
                    </div>
                    <p v-if="acc.last_error" class="max-w-xs truncate text-[11px] text-rose-500" :title="acc.last_error">
                      ⚠ {{ acc.last_error }}
                    </p>
                  </div>
                </td>
                <td class="px-3 py-3">
                  <div class="flex flex-col gap-1">
                    <div>
                      <MetaChip size="xs" :tone="statusTone(acc.computed_status)" strong>
                        {{ statusLabel(acc.computed_status) }}
                      </MetaChip>
                    </div>
                    <span class="text-muted-foreground">{{ formatRemaining(acc.remaining_seconds) }}</span>
                    <span v-if="acc.last_refresh_at" class="text-[11px] text-muted-foreground/80">
                      更新: {{ formatTime(acc.last_refresh_at) }}
                    </span>
                  </div>
                </td>
                <td
                  class="px-3 py-3 font-mono text-[11px] text-muted-foreground whitespace-nowrap"
                  :title="formatFullDateTime(acc.created_at)"
                >
                  {{ formatDateTime(acc.created_at) }}
                </td>
                <td class="px-3 py-3">
                  <MetaChip v-if="acc.custom_proxy" size="xs" tone="info" :title="acc.custom_proxy">
                    自定义代理
                  </MetaChip>
                  <select
                    v-else
                    :value="acc.assigned_node"
                    class="max-w-[200px] rounded-md border border-border bg-background px-2 py-1 text-xs text-foreground"
                    @change="assignNode(acc.id, ($event.target as HTMLSelectElement).value)"
                  >
                    <option value="">自动分配</option>
                    <option
                      v-if="acc.assigned_node && !proxies.some(p => p.name === acc.assigned_node)"
                      :value="acc.assigned_node"
                    >
                      {{ acc.assigned_node }}
                    </option>
                    <option v-for="n in proxies" :key="n.name" :value="n.name">
                      {{ n.name }}{{ n.delay ? ` (${n.delay}ms)` : '' }}
                    </option>
                  </select>
                </td>
                <td class="px-3 py-3 text-center">
                  <input
                    type="checkbox"
                    class="h-4 w-4 cursor-pointer accent-emerald-600"
                    :checked="acc.auto_refresh"
                    @change="toggleAccountAuto(acc.id, ($event.target as HTMLInputElement).checked)"
                  />
                </td>
                <td class="px-3 py-3">
                  <div class="flex flex-wrap justify-end gap-1">
                    <Button size="xs" variant="outline" :disabled="!acc.has_session_json" @click="copyText(acc.session_json || '', 'Session JSON')">Session</Button>
                    <Button size="xs" variant="outline" :disabled="!acc.has_access_token" @click="copyText(acc.access_token, 'Access Token')">AT</Button>
                    <Button size="xs" variant="ghost" @click="copyAccountCreds(acc)">账密</Button>
                    <Button size="xs" variant="outline" :disabled="busyAccountId === acc.id" @click="refreshOne(acc.id)">
                      {{ busyAccountId === acc.id ? '...' : '刷新' }}
                    </Button>
                    <Button size="xs" variant="outline" :disabled="!acc.has_credentials || busyAccountId === acc.id" @click="loginOne(acc.id)">重登</Button>
                    <Button size="xs" variant="ghost" :disabled="!acc.has_access_token || busyAccountId === acc.id" @click="syncOne(acc.id)">入池</Button>
                    <Button size="xs" variant="ghost" @click="openEditModal(acc)">编辑</Button>
                    <Button size="xs" variant="danger" @click="deleteOne(acc)">删</Button>
                  </div>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <!-- ═══════════════════ TAB 2: PROXIES ═══════════════════ -->
      <div v-if="activeTab === 'proxies'" class="space-y-4">
        <div class="flex flex-wrap items-center justify-between gap-3">
          <div class="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
            <span>代理组: <strong class="text-foreground">{{ proxyMeta.group || 'REGISTER-ALL' }}</strong></span>
            <span>·</span>
            <span>当前出口: <strong class="text-foreground">{{ proxyMeta.selected || '--' }}</strong></span>
          </div>
          <div class="flex flex-wrap gap-2">
            <Button size="xs" variant="primary" :disabled="rebalancing" @click="rebalanceProxies">
              {{ rebalancing ? '分配中...' : '一键均衡重分配' }}
            </Button>
            <Button size="xs" variant="outline" :disabled="testingProxies" @click="testProxies">
              {{ testingProxies ? '测速中...' : '全部节点测速' }}
            </Button>
            <Button size="xs" variant="outline" @click="clearCooldowns">清除冷却</Button>
            <Button size="xs" variant="ghost" @click="loadProxies(true)">刷新</Button>
          </div>
        </div>

        <div class="overflow-x-auto rounded-xl border border-border">
          <table class="w-full border-collapse text-left text-xs">
            <thead>
              <tr class="border-b border-border bg-muted/40 text-muted-foreground">
                <th class="px-3 py-2.5 font-medium">节点名称</th>
                <th class="px-3 py-2.5 font-medium">类型</th>
                <th class="px-3 py-2.5 font-medium">状态</th>
                <th class="px-3 py-2.5 font-medium">延迟</th>
                <th class="px-3 py-2.5 font-medium">已分配账号</th>
                <th class="px-3 py-2.5 text-right font-medium">操作</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-border">
              <tr v-if="!proxies.length">
                <td colspan="6" class="px-4 py-10 text-center text-muted-foreground">
                  {{ proxyMeta.error || '未检测到 Mihomo 节点（如未部署 Mihomo，可直接在账号编辑页配置自定义代理）' }}
                </td>
              </tr>
              <tr v-for="n in proxies" :key="n.name" class="hover:bg-muted/20">
                <td class="px-3 py-2.5 font-medium text-foreground">
                  {{ n.name }}
                  <MetaChip v-if="n.selected" size="xs" tone="success" chip-class="ml-1.5">当前出口</MetaChip>
                </td>
                <td class="px-3 py-2.5 font-mono text-muted-foreground">{{ n.type }}</td>
                <td class="px-3 py-2.5">
                  <MetaChip v-if="n.cooling_down" size="xs" tone="danger">冷却 {{ n.cooldown_remaining }}s</MetaChip>
                  <MetaChip v-else-if="n.alive" size="xs" tone="success">健康</MetaChip>
                  <MetaChip v-else size="xs" tone="muted">未知</MetaChip>
                </td>
                <td class="px-3 py-2.5 font-mono" :class="!n.delay ? 'text-muted-foreground' : n.delay < 300 ? 'text-emerald-600 dark:text-emerald-400' : n.delay < 800 ? 'text-amber-500' : 'text-rose-500'">
                  {{ n.delay ? `${n.delay} ms` : '--' }}
                </td>
                <td class="px-3 py-2.5">
                  <MetaChip size="xs" :tone="n.assigned_count ? 'info' : 'muted'">{{ n.assigned_count }} 个</MetaChip>
                </td>
                <td class="px-3 py-2.5 text-right">
                  <Button size="xs" variant="outline" :disabled="n.selected" @click="activateProxy(n.name)">设为当前</Button>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <!-- ═══════════════════ TAB 3: AUTO-REFRESH SETTINGS ═══════════════════ -->
      <div v-if="activeTab === 'settings'" class="space-y-4">
        <div class="grid gap-4 lg:grid-cols-2">
          <div class="space-y-4 rounded-xl border border-border bg-background p-5">
            <h3 class="text-sm font-semibold text-foreground">自动刷新策略</h3>
            <label class="flex cursor-pointer items-center justify-between gap-4 border-b border-border pb-3 text-xs">
              <div>
                <div class="font-medium text-foreground">启用后台自动刷新</div>
                <div class="text-muted-foreground">定时巡检 SQLite 中的账号并自动续期 AT</div>
              </div>
              <input v-model="settingsForm.auto_refresh_enabled" type="checkbox" class="h-4 w-4 accent-emerald-600" />
            </label>
            <label class="flex cursor-pointer items-center justify-between gap-4 border-b border-border pb-3 text-xs">
              <div>
                <div class="font-medium text-foreground">ST 失效时自动密码 + TOTP 重登</div>
                <div class="text-muted-foreground">ST 无法刷出 AT 时自动降级走重登链路</div>
              </div>
              <input v-model="settingsForm.fallback_relogin" type="checkbox" class="h-4 w-4 accent-emerald-600" />
            </label>
            <div class="grid gap-3 sm:grid-cols-3">
              <label class="block text-xs">
                <span class="mb-1 block text-muted-foreground">巡检间隔（秒，最小 30）</span>
                <input v-model.number="settingsForm.refresh_check_interval_sec" type="number" min="30" max="86400" class="w-full rounded-lg border border-border bg-card px-3 py-2 text-xs text-foreground" />
              </label>
              <label class="block text-xs">
                <span class="mb-1 block text-muted-foreground">过期前提前刷新（分钟，约 {{ ((settingsForm.refresh_before_expiry_min || 0) / 1440).toFixed(1) }} 天）</span>
                <input v-model.number="settingsForm.refresh_before_expiry_min" type="number" min="5" max="43200" class="w-full rounded-lg border border-border bg-card px-3 py-2 text-xs text-foreground" />
              </label>
              <label class="block text-xs">
                <span class="mb-1 block text-muted-foreground">自动续期/登录并发数（1~16）</span>
                <input v-model.number="settingsForm.batch_concurrency" type="number" min="1" max="16" class="w-full rounded-lg border border-border bg-card px-3 py-2 text-xs text-foreground" />
              </label>
            </div>
          </div>

          <div class="space-y-4 rounded-xl border border-border bg-background p-5">
            <h3 class="text-sm font-semibold text-foreground">代理策略与号池同步</h3>
            <div class="grid gap-3 sm:grid-cols-2">
              <label class="block text-xs">
                <span class="mb-1 block text-muted-foreground">自动分配策略</span>
                <select v-model="settingsForm.proxy_strategy" class="w-full rounded-lg border border-border bg-card px-3 py-2 text-xs text-foreground">
                  <option value="least_used">负载均衡优先（推荐）</option>
                  <option value="lowest_delay">最低延迟优先</option>
                  <option value="round_robin">顺序轮询</option>
                </select>
              </label>
              <label class="block text-xs">
                <span class="mb-1 block text-muted-foreground">失败换节点最大重试次数</span>
                <input v-model.number="settingsForm.max_proxy_retries" type="number" min="1" max="10" class="w-full rounded-lg border border-border bg-card px-3 py-2 text-xs text-foreground" />
              </label>
            </div>
            <label class="flex cursor-pointer items-center justify-between gap-4 border-b border-border pb-3 text-xs">
              <div>
                <div class="font-medium text-foreground">自动同步新 AT 到本机号池</div>
                <div class="text-muted-foreground">拿到新 AT 后直接写入当前 gptGrok2api 号池（可叠加外部地址）</div>
              </div>
              <input v-model="settingsForm.auto_sync_grok" type="checkbox" class="h-4 w-4 accent-emerald-600" />
            </label>
            <div class="grid gap-3 sm:grid-cols-2">
              <label class="block text-xs">
                <span class="mb-1 block text-muted-foreground">可选外部同步 API（留空仅写本机）</span>
                <input v-model="settingsForm.grok_api_url" type="text" placeholder="留空即可直写本机号池" class="w-full rounded-lg border border-border bg-card px-3 py-2 font-mono text-xs text-foreground" />
              </label>
              <label class="block text-xs">
                <span class="mb-1 block text-muted-foreground">外部同步 Token {{ settingsForm.grok_api_token_configured ? '（已配置）' : '' }}</span>
                <input v-model="settingsForm.grok_api_token" type="password" placeholder="留空保持不变" class="w-full rounded-lg border border-border bg-card px-3 py-2 text-xs text-foreground" />
              </label>
            </div>
          </div>
        </div>
        <div class="flex justify-end">
          <Button size="sm" variant="primary" :disabled="savingSettings" @click="saveSettings">
            {{ savingSettings ? '保存中...' : '保存策略配置' }}
          </Button>
        </div>
      </div>

      <!-- ═══════════════════ TAB 4: WEBDAV CLOUD BACKUP ═══════════════════ -->
      <div v-if="activeTab === 'backup'" class="space-y-4">
        <!-- Status Hero -->
        <div class="flex flex-wrap items-center justify-between gap-4 rounded-xl border border-border bg-background px-5 py-4">
          <div class="flex flex-wrap items-center gap-6 text-xs">
            <div>
              <div class="text-muted-foreground">备份引擎</div>
              <div class="mt-0.5 font-semibold text-foreground">
                {{ !backupConfig?.url ? '未配置' : backupConfig.enabled ? '自动备份运行中' : '已配置（仅手动）' }}
              </div>
            </div>
            <div>
              <div class="text-muted-foreground">加密保护</div>
              <div class="mt-0.5 font-semibold" :class="backupConfig?.status.encrypt_enabled ? 'text-emerald-600 dark:text-emerald-400' : 'text-amber-500'">
                {{ backupConfig?.status.encrypt_enabled ? '🔒 AES-256-GCM' : '⚠ 未加密 (GZIP)' }}
              </div>
            </div>
            <div>
              <div class="text-muted-foreground">上次备份</div>
              <div class="mt-0.5 font-semibold text-foreground">
                {{ backupConfig?.status.last_backup_at ? `${formatTime(backupConfig.status.last_backup_at)} (${formatBytes(backupConfig.status.last_size)})` : '暂无' }}
              </div>
            </div>
            <div>
              <div class="text-muted-foreground">云端版本 / 占用</div>
              <div class="mt-0.5 font-semibold text-foreground">
                {{ remoteConfigured ? `${remoteBackups.length} 份 · ${formatBytes(remoteTotalSize)}` : '未连接' }}
              </div>
            </div>
          </div>
          <div class="flex flex-wrap gap-2">
            <Button size="sm" variant="primary" :disabled="runningBackup" @click="runBackupNow">
              {{ runningBackup ? '快照上传中...' : '立即备份到 WebDAV' }}
            </Button>
            <Button size="sm" variant="outline" :disabled="testingBackup" @click="testWebDAV">
              {{ testingBackup ? '诊断中...' : '三步测试连接' }}
            </Button>
            <Button size="sm" variant="outline" @click="createLocalSnapshotNow">创建本地快照</Button>
          </div>
        </div>

        <div class="grid gap-5 lg:grid-cols-[minmax(340px,430px)_minmax(0,1fr)]">
          <!-- Left Config Form -->
          <div class="space-y-4 rounded-xl border border-border bg-background p-5 text-xs">
            <h3 class="text-sm font-semibold text-foreground">WebDAV 连接与自动策略</h3>

            <div>
              <div class="mb-1.5 text-muted-foreground">服务商快速模板：</div>
              <div class="flex flex-wrap gap-1.5">
                <button
                  v-for="(preset, key) in DAV_PRESETS"
                  :key="key"
                  type="button"
                  class="rounded-md border border-border bg-card px-2.5 py-1 text-xs text-muted-foreground transition-colors hover:border-foreground/50 hover:text-foreground"
                  @click="applyDavPreset(String(key))"
                >
                  {{ preset.label }}
                </button>
              </div>
              <p v-if="davPresetTip" class="mt-2 rounded-lg border border-blue-500/30 bg-blue-500/10 px-3 py-2 text-[11px] text-blue-600 dark:text-blue-300">
                {{ davPresetTip }}
              </p>
            </div>

            <label class="block">
              <span class="mb-1 block text-muted-foreground">WebDAV 地址</span>
              <input v-model="backupForm.url" type="text" placeholder="https://dav.jianguoyun.com/dav" class="w-full rounded-lg border border-border bg-card px-3 py-2 font-mono text-xs text-foreground" />
            </label>
            <label class="block">
              <span class="mb-1 block text-muted-foreground">远程目录（不存在自动创建）</span>
              <input v-model="backupForm.remote_dir" type="text" placeholder="/st2at-backups" class="w-full rounded-lg border border-border bg-card px-3 py-2 font-mono text-xs text-foreground" />
            </label>
            <div class="grid gap-2.5 sm:grid-cols-2">
              <label class="block">
                <span class="mb-1 block text-muted-foreground">用户名</span>
                <input v-model="backupForm.username" type="text" autocomplete="off" class="w-full rounded-lg border border-border bg-card px-3 py-2 text-xs text-foreground" />
              </label>
              <label class="block">
                <span class="mb-1 block text-muted-foreground">密码 / 应用密码 {{ backupConfig?.password_configured ? '(已存)' : '' }}</span>
                <input v-model="backupForm.password" type="password" autocomplete="new-password" placeholder="留空保持不变" class="w-full rounded-lg border border-border bg-card px-3 py-2 text-xs text-foreground" />
              </label>
            </div>
            <div class="flex flex-wrap gap-4 text-muted-foreground">
              <label class="inline-flex cursor-pointer items-center gap-1.5">
                <input v-model="backupForm.verify_tls" type="checkbox" class="accent-emerald-600" /> 校验 TLS 证书
              </label>
              <label class="inline-flex cursor-pointer items-center gap-1.5">
                <input v-model="backupForm.use_proxy" type="checkbox" class="accent-emerald-600" /> 经 Mihomo 代理连接
              </label>
            </div>

            <!-- Inline 3-Step Diagnostics Result -->
            <div v-if="davTestResult" class="rounded-lg border border-border bg-card p-3">
              <div class="mb-2 flex items-center justify-between font-medium">
                <span :class="davTestResult.ok ? 'text-emerald-600 dark:text-emerald-400' : 'text-rose-500'">
                  {{ davTestResult.ok ? '✓ 连接诊断全部通过' : '✕ 连接诊断未通过' }}
                </span>
                <span v-if="davTestResult.latency_ms" class="font-mono text-muted-foreground">{{ davTestResult.latency_ms }} ms</span>
              </div>
              <div class="space-y-1">
                <div v-for="step in davTestResult.steps" :key="step.name" class="flex items-center justify-between gap-2 text-[11px]">
                  <span>
                    <span :class="step.ok ? 'text-emerald-500' : 'text-rose-500'">{{ step.ok ? '✔' : '✘' }}</span>
                    {{ step.label }}
                  </span>
                  <span class="truncate text-muted-foreground">{{ step.detail }}</span>
                </div>
              </div>
            </div>

            <div class="border-t border-border pt-3">
              <label class="flex cursor-pointer items-center justify-between gap-2">
                <div>
                  <div class="font-medium text-foreground">客户端 AES-256-GCM 零知识加密</div>
                  <div class="text-[11px] text-muted-foreground">本地加密后上传，防止第三方网盘泄露账密与 Token</div>
                </div>
                <input v-model="backupForm.encrypt_enabled" type="checkbox" class="h-4 w-4 accent-emerald-600" />
              </label>
              <div v-if="backupForm.encrypt_enabled" class="mt-2.5 flex gap-2">
                <input
                  v-model="backupForm.encrypt_password"
                  :type="showEncPassword ? 'text' : 'password'"
                  autocomplete="new-password"
                  :placeholder="backupConfig?.encrypt_password_configured ? '已设置加密口令（留空保持不变）' : '请设置加密口令'"
                  class="min-w-0 flex-1 rounded-lg border border-border bg-card px-3 py-1.5 text-xs text-foreground"
                />
                <Button size="xs" variant="outline" @click="generateEncPassword">随机生成</Button>
              </div>
            </div>

            <div class="space-y-2.5 border-t border-border pt-3">
              <label class="flex cursor-pointer items-center justify-between">
                <span class="font-medium text-foreground">启用自动备份</span>
                <input v-model="backupForm.enabled" type="checkbox" class="h-4 w-4 accent-emerald-600" />
              </label>
              <label class="flex cursor-pointer items-center justify-between">
                <span class="text-muted-foreground">账号/Token 变更后自动备份（60s 防抖）</span>
                <input v-model="backupForm.on_change_enabled" type="checkbox" class="h-4 w-4 accent-emerald-600" />
              </label>
              <label class="flex cursor-pointer items-center justify-between">
                <span class="text-muted-foreground">SHA-256 无变更跳过定时上传</span>
                <input v-model="backupForm.skip_if_unchanged" type="checkbox" class="h-4 w-4 accent-emerald-600" />
              </label>
              <div class="grid gap-2.5 sm:grid-cols-3">
                <label class="block">
                  <span class="mb-1 block text-muted-foreground">定时周期(分)</span>
                  <input v-model.number="backupForm.interval_min" type="number" min="5" max="43200" class="w-full rounded-lg border border-border bg-card px-2.5 py-1.5 text-xs text-foreground" />
                </label>
                <label class="block">
                  <span class="mb-1 block text-muted-foreground">保留最新份数</span>
                  <input v-model.number="backupForm.retention_count" type="number" min="1" max="500" class="w-full rounded-lg border border-border bg-card px-2.5 py-1.5 text-xs text-foreground" />
                </label>
                <label class="block">
                  <span class="mb-1 block text-muted-foreground">保留天数(0不限)</span>
                  <input v-model.number="backupForm.retention_days" type="number" min="0" max="3650" class="w-full rounded-lg border border-border bg-card px-2.5 py-1.5 text-xs text-foreground" />
                </label>
              </div>
            </div>

            <div class="flex justify-end gap-2 pt-2">
              <Button size="xs" variant="outline" :disabled="testingBackup" @click="testWebDAV">测试当前表单</Button>
              <Button size="xs" variant="primary" :disabled="savingBackup" @click="saveBackupConfig">
                {{ savingBackup ? '保存中...' : '保存备份配置' }}
              </Button>
            </div>
          </div>

          <!-- Right Remote Versions & Local Snapshots -->
          <div class="space-y-3">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <div class="flex gap-1.5">
                <button
                  type="button"
                  class="rounded-full border px-3 py-1 text-xs"
                  :class="backupSubtab === 'remote' ? 'border-foreground bg-foreground text-background font-medium' : 'border-border text-muted-foreground'"
                  @click="backupSubtab = 'remote'"
                >
                  WebDAV 云端版本 ({{ remoteBackups.length }})
                </button>
                <button
                  type="button"
                  class="rounded-full border px-3 py-1 text-xs"
                  :class="backupSubtab === 'local' ? 'border-foreground bg-foreground text-background font-medium' : 'border-border text-muted-foreground'"
                  @click="backupSubtab = 'local'"
                >
                  本地保护快照 ({{ localSnapshots.length }})
                </button>
              </div>
              <Button size="xs" variant="ghost" @click="loadBackupLists(true)">刷新列表</Button>
            </div>

            <!-- Remote Versions Table -->
            <div v-if="backupSubtab === 'remote'" class="overflow-x-auto rounded-xl border border-border">
              <table class="w-full border-collapse text-left text-xs">
                <thead>
                  <tr class="border-b border-border bg-muted/40 text-muted-foreground">
                    <th class="px-3 py-2.5 font-medium">备份文件 / 时间</th>
                    <th class="px-3 py-2.5 font-medium">格式</th>
                    <th class="px-3 py-2.5 font-medium">大小</th>
                    <th class="px-3 py-2.5 text-right font-medium">操作</th>
                  </tr>
                </thead>
                <tbody class="divide-y divide-border">
                  <tr v-if="!remoteConfigured">
                    <td colspan="4" class="px-4 py-10 text-center text-muted-foreground">尚未配置 WebDAV 服务器，请在左侧填写并保存。</td>
                  </tr>
                  <tr v-else-if="remoteError">
                    <td colspan="4" class="px-4 py-8 text-center text-rose-500">读取云端列表失败: {{ remoteError }}</td>
                  </tr>
                  <tr v-else-if="!remoteBackups.length">
                    <td colspan="4" class="px-4 py-10 text-center text-muted-foreground">远端目录暂无备份，点击「立即备份到 WebDAV」创建首份备份。</td>
                  </tr>
                  <tr v-for="item in remoteBackups" :key="item.filename" class="hover:bg-muted/20">
                    <td class="px-3 py-2.5">
                      <div class="font-mono font-medium text-foreground">{{ item.filename }}</div>
                      <div class="text-[11px] text-muted-foreground">{{ formatTime(item.created_at) }}</div>
                    </td>
                    <td class="px-3 py-2.5">
                      <MetaChip size="xs" :tone="item.encrypted ? 'success' : 'warning'">
                        {{ item.encrypted ? '🔒 AES-256' : '🗜 GZIP' }}
                      </MetaChip>
                    </td>
                    <td class="px-3 py-2.5 font-mono text-muted-foreground">{{ formatBytes(item.size) }}</td>
                    <td class="px-3 py-2.5">
                      <div class="flex justify-end gap-1">
                        <Button size="xs" variant="outline" @click="openRestoreModal(item)">预检并恢复</Button>
                        <Button size="xs" variant="ghost" @click="downloadRemote(item.filename)">下载</Button>
                        <Button size="xs" variant="danger" @click="deleteRemote(item.filename)">删</Button>
                      </div>
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>

            <!-- Local Protection Snapshots Table -->
            <div v-else class="overflow-x-auto rounded-xl border border-border">
              <table class="w-full border-collapse text-left text-xs">
                <thead>
                  <tr class="border-b border-border bg-muted/40 text-muted-foreground">
                    <th class="px-3 py-2.5 font-medium">本地快照文件</th>
                    <th class="px-3 py-2.5 font-medium">创建时间</th>
                    <th class="px-3 py-2.5 font-medium">大小</th>
                    <th class="px-3 py-2.5 text-right font-medium">操作</th>
                  </tr>
                </thead>
                <tbody class="divide-y divide-border">
                  <tr v-if="!localSnapshots.length">
                    <td colspan="4" class="px-4 py-10 text-center text-muted-foreground">暂无本地快照（每次云端恢复前都会自动在此创建防误覆快照）。</td>
                  </tr>
                  <tr v-for="snap in localSnapshots" :key="snap.filename" class="hover:bg-muted/20">
                    <td class="px-3 py-2.5 font-mono font-medium text-foreground">{{ snap.filename }}</td>
                    <td class="px-3 py-2.5 text-muted-foreground">{{ formatTime(snap.created_at) }}</td>
                    <td class="px-3 py-2.5 font-mono text-muted-foreground">{{ formatBytes(snap.size) }}</td>
                    <td class="px-3 py-2.5">
                      <div class="flex justify-end gap-1">
                        <Button size="xs" variant="outline" @click="restoreSnapshot(snap.filename)">一键回滚</Button>
                        <Button size="xs" variant="danger" @click="deleteSnapshot(snap.filename)">删</Button>
                      </div>
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>
        </div>
      </div>

      <!-- ═══════════════════ TAB 5: LOGS ═══════════════════ -->
      <div v-if="activeTab === 'logs'" class="space-y-3">
        <div class="flex items-center justify-between gap-2">
          <select
            v-model="logActionFilter"
            class="rounded-lg border border-border bg-background px-3 py-1.5 text-xs text-foreground"
            @change="loadLogs"
          >
            <option value="all">全部事件</option>
            <option value="auto_refresh">自动刷新</option>
            <option value="refresh">手动刷新</option>
            <option value="login">登录</option>
            <option value="relogin">自动降级重登</option>
            <option value="proxy_assign">代理分配</option>
            <option value="sync">号池同步</option>
            <option value="import">导入</option>
            <option value="webdav_backup">WebDAV 备份</option>
            <option value="webdav_restore">WebDAV 恢复</option>
          </select>
          <Button size="xs" variant="ghost" @click="loadLogs">刷新日志</Button>
        </div>

        <div class="overflow-x-auto rounded-xl border border-border">
          <table class="w-full border-collapse text-left text-xs">
            <thead>
              <tr class="border-b border-border bg-muted/40 text-muted-foreground">
                <th class="w-40 px-3 py-2.5 font-medium">时间</th>
                <th class="w-28 px-3 py-2.5 font-medium">事件</th>
                <th class="w-20 px-3 py-2.5 font-medium">状态</th>
                <th class="px-3 py-2.5 font-medium">账号</th>
                <th class="px-3 py-2.5 font-medium">代理</th>
                <th class="px-3 py-2.5 font-medium">详情</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-border">
              <tr v-if="!logs.length">
                <td colspan="6" class="px-4 py-10 text-center text-muted-foreground">暂无运行日志</td>
              </tr>
              <tr v-for="log in logs" :key="log.id" class="hover:bg-muted/20">
                <td class="px-3 py-2 font-mono text-muted-foreground">{{ formatTime(log.created_at) }}</td>
                <td class="px-3 py-2"><MetaChip size="xs">{{ log.action }}</MetaChip></td>
                <td class="px-3 py-2">
                  <MetaChip size="xs" :tone="log.status === 'ok' ? 'success' : log.status === 'error' ? 'danger' : 'muted'">
                    {{ log.status }}
                  </MetaChip>
                </td>
                <td class="px-3 py-2 font-mono">{{ log.email || '-' }}</td>
                <td class="px-3 py-2 text-muted-foreground">{{ log.proxy_used || '-' }}</td>
                <td class="px-3 py-2 text-foreground">{{ log.message }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </PagePanel>

    <!-- ═══════════════ MODAL: IMPORT ACCOUNTS ═══════════════ -->
    <ModalShell :open="isImportOpen" max-width="38rem" panel-class="p-6" close-on-backdrop @close="isImportOpen = false">
      <ModalHeader title="批量导入账号到 SQLite" subtitle="每行一个：email----密码----totp_secret（可选追加 ----session_token）" :bordered="false" flush @close="isImportOpen = false" />
      <div class="mt-4 space-y-3 text-xs">
        <textarea
          v-model="importForm.text"
          rows="6"
          placeholder="user@icloud.com----Password123!----BASE32TOTPSECRET"
          class="w-full rounded-xl border border-border bg-background p-3 font-mono text-xs text-foreground outline-none focus:border-foreground/50"
        />
        <p class="text-muted-foreground">{{ importPreviewText }}</p>
        <div class="grid gap-3 sm:grid-cols-2">
          <label class="block">
            <span class="mb-1 block text-muted-foreground">默认登录地区</span>
            <select v-model="importForm.proxy_region" class="w-full rounded-lg border border-border bg-background px-3 py-2 text-xs text-foreground">
              <option value="JP">JP (日本)</option>
              <option value="US">US (美国)</option>
              <option value="SG">SG (新加坡)</option>
              <option value="DE">DE (德国)</option>
            </select>
          </label>
          <div class="flex flex-col justify-center gap-2 pt-3">
            <label class="inline-flex cursor-pointer items-center gap-2">
              <input v-model="importForm.auto_refresh" type="checkbox" class="accent-emerald-600" /> 加入自动刷新队列
            </label>
            <label class="inline-flex cursor-pointer items-center gap-2">
              <input v-model="importForm.auto_login" type="checkbox" class="accent-emerald-600" /> 导入后自动登录拿 ST+AT 并入号池
            </label>
          </div>
        </div>
      </div>
      <ModalFooter class="mt-5" :bordered="false" flush>
        <Button size="xs" variant="outline" @click="isImportOpen = false">取消</Button>
        <Button size="xs" variant="primary" :disabled="submittingImport" @click="submitImport">
          {{ submittingImport ? '导入中...' : '导入并分配代理' }}
        </Button>
      </ModalFooter>
    </ModalShell>

    <!-- ═══════════════ MODAL: EDIT ACCOUNT ═══════════════ -->
    <ModalShell :open="isEditOpen" max-width="38rem" panel-class="p-6" close-on-backdrop @close="isEditOpen = false">
      <ModalHeader :title="`编辑账号 · ${editForm.email}`" :bordered="false" flush @close="isEditOpen = false" />
      <div class="mt-4 space-y-3 text-xs">
        <div class="grid gap-3 sm:grid-cols-2">
          <label class="block">
            <span class="mb-1 block text-muted-foreground">密码</span>
            <input v-model="editForm.password" type="text" class="w-full rounded-lg border border-border bg-background px-3 py-2 text-xs text-foreground" />
          </label>
          <label class="block">
            <span class="mb-1 block text-muted-foreground">TOTP 密钥</span>
            <input v-model="editForm.totp_secret" type="text" class="w-full rounded-lg border border-border bg-background px-3 py-2 font-mono text-xs text-foreground" />
          </label>
        </div>
        <div class="grid gap-3 sm:grid-cols-2">
          <label class="block">
            <span class="mb-1 block text-muted-foreground">Workspace ID（可选）</span>
            <input v-model="editForm.workspace_id" type="text" class="w-full rounded-lg border border-border bg-background px-3 py-2 font-mono text-xs text-foreground" />
          </label>
          <label class="block">
            <span class="mb-1 block text-muted-foreground">登录地区</span>
            <input v-model="editForm.proxy_region" type="text" class="w-full rounded-lg border border-border bg-background px-3 py-2 text-xs text-foreground" />
          </label>
        </div>
        <label class="block">
          <span class="mb-1 block text-muted-foreground">自定义独立代理（留空则由 Mihomo 自动分配）</span>
          <input v-model="editForm.custom_proxy" type="text" placeholder="http://user:pass@host:port 或 host:port:user:pass" class="w-full rounded-lg border border-border bg-background px-3 py-2 font-mono text-xs text-foreground" />
        </label>
        <label class="block">
          <span class="mb-1 block text-muted-foreground">Session Token (ST)</span>
          <textarea v-model="editForm.session_token" rows="3" class="w-full rounded-lg border border-border bg-background p-2.5 font-mono text-xs text-foreground" />
        </label>
      </div>
      <ModalFooter class="mt-5" :bordered="false" flush>
        <Button size="xs" variant="outline" @click="isEditOpen = false">取消</Button>
        <Button size="xs" variant="primary" :disabled="savingEdit" @click="saveEdit">
          {{ savingEdit ? '保存中...' : '保存修改' }}
        </Button>
      </ModalFooter>
    </ModalShell>

    <!-- ═══════════════ MODAL: EXPORT JSON ═══════════════ -->
    <ModalShell :open="isExportOpen" max-width="40rem" panel-class="p-6" close-on-backdrop @close="isExportOpen = false">
      <ModalHeader :title="exportTitle" :bordered="false" flush @close="isExportOpen = false" />
      <pre class="mt-4 max-h-80 overflow-auto rounded-xl border border-border bg-background p-3 font-mono text-[11px] text-foreground">{{ exportJsonText }}</pre>
      <ModalFooter class="mt-5" :bordered="false" flush>
        <Button size="xs" variant="outline" @click="isExportOpen = false">关闭</Button>
        <Button size="xs" variant="outline" @click="copyText(exportJsonText, 'JSON')">复制 JSON</Button>
        <Button size="xs" variant="primary" @click="downloadExportJson">下载 .json</Button>
      </ModalFooter>
    </ModalShell>

    <!-- ═══════════════ MODAL: SAFE RESTORE WIZARD ═══════════════ -->
    <ModalShell :open="isRestoreOpen" max-width="36rem" panel-class="p-6" close-on-backdrop @close="isRestoreOpen = false">
      <ModalHeader title="WebDAV 安全恢复向导" subtitle="先下载解密预检完整性，确认无误再覆盖恢复" :bordered="false" flush @close="isRestoreOpen = false" />
      <div class="mt-4 space-y-3 text-xs">
        <div class="flex flex-wrap items-center gap-2">
          <span class="text-muted-foreground">目标文件：</span>
          <strong class="font-mono text-foreground">{{ restoreTarget?.filename }}</strong>
          <MetaChip v-if="restoreTarget" size="xs" :tone="restoreTarget.encrypted ? 'success' : 'warning'">
            {{ restoreTarget.encrypted ? '🔒 AES-256-GCM' : '🗜 GZIP' }}
          </MetaChip>
        </div>

        <label v-if="restoreTarget?.encrypted" class="block">
          <span class="mb-1 block text-muted-foreground">解密口令（留空默认使用已保存的加密口令）</span>
          <input v-model="restorePassword" type="password" placeholder="跨机器或更换口令时可在此手动输入" class="w-full rounded-lg border border-border bg-background px-3 py-2 text-xs text-foreground" />
        </label>

        <div class="flex items-center gap-3">
          <Button size="xs" variant="outline" :disabled="inspectingRestore" @click="inspectRestoreTarget">
            {{ inspectingRestore ? '正在下载解密校验...' : '1. 下载并预检完整性' }}
          </Button>
          <span class="text-muted-foreground">预检不会修改当前本地数据</span>
        </div>

        <div v-if="restoreManifest" class="grid grid-cols-2 gap-3 rounded-xl border border-emerald-500/35 bg-emerald-500/10 p-3.5">
          <div>
            <div class="text-muted-foreground">SQLite 完整性</div>
            <div class="font-semibold text-emerald-600 dark:text-emerald-400">✔ {{ restoreManifest.integrity }}</div>
          </div>
          <div>
            <div class="text-muted-foreground">账号总数 / 含 AT</div>
            <div class="font-semibold text-foreground">{{ restoreManifest.total_accounts }} / {{ restoreManifest.active_accounts }}</div>
          </div>
          <div>
            <div class="text-muted-foreground">备份时间</div>
            <div class="font-semibold text-foreground">{{ formatTime(restoreManifest.created_at) }}</div>
          </div>
          <div>
            <div class="text-muted-foreground">数据库体积</div>
            <div class="font-mono font-semibold text-foreground">{{ formatBytes(restoreManifest.db_size) }}</div>
          </div>
          <div class="col-span-2">
            <div class="text-muted-foreground">SHA-256</div>
            <div class="truncate font-mono text-[11px] text-foreground">{{ restoreManifest.db_sha256 }}</div>
          </div>
        </div>

        <div v-if="restoreManifest" class="rounded-lg border border-amber-500/35 bg-amber-500/10 px-3 py-2 text-[11px] text-amber-700 dark:text-amber-300">
          🛡 执行恢复前，系统会自动把当前本地 SQLite 存为「本地保护快照」，随时可一键回滚。
        </div>
      </div>
      <ModalFooter class="mt-5" :bordered="false" flush>
        <Button size="xs" variant="outline" @click="isRestoreOpen = false">取消</Button>
        <Button
          v-if="restoreManifest"
          size="xs"
          variant="primary"
          :disabled="restoringBackup"
          @click="confirmRestore"
        >
          {{ restoringBackup ? '恢复中...' : '2. 确认覆盖恢复' }}
        </Button>
      </ModalFooter>
    </ModalShell>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { Button } from 'nanocat-ui'
import ConsoleSegmentedTabs from '@/components/ai/ConsoleSegmentedTabs.vue'
import MetaChip from '@/components/ai/MetaChip.vue'
import ModalFooter from '@/components/ai/ModalFooter.vue'
import ModalHeader from '@/components/ai/ModalHeader.vue'
import ModalShell from '@/components/ai/ModalShell.vue'
import PagePanel from '@/components/ai/PagePanel.vue'
import PanelHeader from '@/components/ai/PanelHeader.vue'
import { useConfirmDialog } from '@/composables/useConfirmDialog'
import { useToast } from '@/composables/useToast'
import {
  st2atApi,
  type BackupManifest,
  type LocalSnapshotItem,
  type RemoteBackupItem,
  type St2atAccount,
  type St2atJob,
  type St2atLogItem,
  type St2atOverview,
  type St2atProxyNode,
  type WebDAVConfig,
  type WebDAVTestResult,
} from '@/api/st2at'

defineOptions({ name: 'St2at' })

const toast = useToast()
const confirmDialog = useConfirmDialog()

const activeTab = ref<'accounts' | 'proxies' | 'settings' | 'backup' | 'logs'>('accounts')
const refreshingPage = ref(false)
const overview = ref<St2atOverview | null>(null)

// Accounts
const accounts = ref<St2atAccount[]>([])
const searchText = ref('')
const statusFilter = ref('all')
const sortOrder = ref<'desc' | 'asc'>('desc')
const importPreset = ref<'all' | 'today' | '24h' | '3d' | '7d' | 'custom'>('all')
const importDateFrom = ref('')
const importDateTo = ref('')
const selectedIds = ref<number[]>([])
const busyAccountId = ref<number | null>(null)
const importingPool = ref(false)
const activeJob = ref<St2atJob | null>(null)
const jobTitle = ref('')
let jobTimer: ReturnType<typeof setInterval> | null = null

// Proxies
const proxies = ref<St2atProxyNode[]>([])
const proxyMeta = reactive({ group: 'REGISTER-ALL', selected: '', error: '' })
const testingProxies = ref(false)
const rebalancing = ref(false)

// Settings
const savingSettings = ref(false)
const settingsForm = reactive({
  auto_refresh_enabled: true,
  refresh_check_interval_sec: 300,
  refresh_before_expiry_min: 7200,
  batch_concurrency: 5,
  fallback_relogin: true,
  auto_sync_grok: true,
  grok_api_url: '',
  grok_api_token: '',
  grok_api_token_configured: false,
  proxy_strategy: 'least_used',
  max_proxy_retries: 3,
})

// WebDAV Backup
const backupSubtab = ref<'remote' | 'local'>('remote')
const backupConfig = ref<WebDAVConfig | null>(null)
const remoteBackups = ref<RemoteBackupItem[]>([])
const remoteConfigured = ref(false)
const remoteTotalSize = ref(0)
const remoteError = ref('')
const localSnapshots = ref<LocalSnapshotItem[]>([])
const davPresetTip = ref('')
const davTestResult = ref<WebDAVTestResult | null>(null)
const showEncPassword = ref(false)
const savingBackup = ref(false)
const testingBackup = ref(false)
const runningBackup = ref(false)
const backupForm = reactive({
  enabled: false,
  url: '',
  username: '',
  password: '',
  remote_dir: '/st2at-backups',
  verify_tls: true,
  use_proxy: false,
  encrypt_enabled: true,
  encrypt_password: '',
  interval_min: 360,
  on_change_enabled: true,
  skip_if_unchanged: true,
  retention_count: 20,
  retention_days: 30,
})

// Logs
const logs = ref<St2atLogItem[]>([])
const logActionFilter = ref('all')

// Modals
const isImportOpen = ref(false)
const submittingImport = ref(false)
const importForm = reactive({
  text: '',
  proxy_region: 'JP',
  auto_refresh: true,
  auto_login: true,
})

const isEditOpen = ref(false)
const savingEdit = ref(false)
const editForm = reactive({
  id: 0,
  email: '',
  password: '',
  totp_secret: '',
  workspace_id: '',
  proxy_region: 'JP',
  custom_proxy: '',
  session_token: '',
})

const isExportOpen = ref(false)
const exportTitle = ref('导出账号 JSON')
const exportJsonText = ref('')

const isRestoreOpen = ref(false)
const restoreTarget = ref<RemoteBackupItem | null>(null)
const restorePassword = ref('')
const inspectingRestore = ref(false)
const restoringBackup = ref(false)
const restoreManifest = ref<BackupManifest | null>(null)

const DAV_PRESETS: Record<string, { label: string; url: string; dir: string; useProxy: boolean; verifyTls: boolean; tip: string }> = {
  jianguoyun: {
    label: '坚果云',
    url: 'https://dav.jianguoyun.com/dav',
    dir: '/st2at-backups',
    useProxy: false,
    verifyTls: true,
    tip: '坚果云提示：请在「账户信息 → 安全选项 → 第三方应用管理」创建专用应用密码（勿填登录密码）。',
  },
  nextcloud: {
    label: 'Nextcloud',
    url: 'https://your-nextcloud.example.com/remote.php/dav/files/USERNAME',
    dir: '/st2at-backups',
    useProxy: false,
    verifyTls: true,
    tip: 'Nextcloud 提示：将 USERNAME 替换为你的用户名，建议使用应用专用密码。',
  },
  alist: {
    label: 'Alist',
    url: 'http://127.0.0.1:5244/dav',
    dir: '/st2at-backups',
    useProxy: false,
    verifyTls: true,
    tip: 'Alist / OpenList 提示：请确保所用账号具备 WebDAV 读/写/删除权限。',
  },
  synology: {
    label: '群晖 NAS',
    url: 'https://your-nas.example.com:5006',
    dir: '/st2at-backups',
    useProxy: false,
    verifyTls: false,
    tip: '群晖提示：HTTPS 默认 5006 端口，自签名证书请取消勾选「校验 TLS 证书」。',
  },
  infinicloud: {
    label: 'InfiniCLOUD',
    url: 'https://teracloud.jp/dav',
    dir: '/st2at-backups',
    useProxy: true,
    verifyTls: true,
    tip: 'InfiniCLOUD 提示：请在 My Page 开启 Apps Connection 获取专用密码，建议勾选经代理连接。',
  },
}

const statusFilterOptions = [
  { label: '全部', value: 'all' },
  { label: '有效', value: 'active' },
  { label: '即将过期', value: 'expiring' },
  { label: '待登录', value: 'pending' },
  { label: '已过期', value: 'expired' },
  { label: '异常', value: 'error' },
]

const importDatePresets: Array<{ label: string; value: 'all' | 'today' | '24h' | '3d' | '7d' }> = [
  { label: '全部', value: 'all' },
  { label: '今天', value: 'today' },
  { label: '近24小时', value: '24h' },
  { label: '近3天', value: '3d' },
  { label: '近7天', value: '7d' },
]

const tabOptions = computed(() => [
  { label: `账号库 (${overview.value?.accounts.total ?? 0})`, value: 'accounts' },
  { label: `Mihomo 代理池 (${overview.value?.proxies.total ?? 0})`, value: 'proxies' },
  { label: '自动刷新策略', value: 'settings' },
  { label: 'WebDAV 云端备份', value: 'backup' },
  { label: '运行日志', value: 'logs' },
])

const validRate = computed(() => {
  const total = overview.value?.accounts.total || 0
  const active = overview.value?.accounts.active || 0
  return total ? Math.round((active / total) * 100) : 0
})

const importPreviewText = computed(() => {
  const lines = importForm.text.split('\n').map(s => s.trim()).filter(s => s && !s.startsWith('#'))
  if (!lines.length) return '等待粘贴账号...'
  let valid = 0
  let invalid = 0
  for (const line of lines) {
    const parts = line.split('----')
    if (parts.length >= 3 && parts[0].includes('@')) valid++
    else invalid++
  }
  return `已识别有效账号 ${valid} 条${invalid ? `，格式异常 ${invalid} 行` : ''}`
})

// ── Helpers ──────────────────────────────────────────────────────────────────

function formatTime(iso?: string | null) {
  if (!iso) return '--'
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return iso
  return d.toLocaleString('zh-CN', { hour12: false, month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' })
}

function formatDateTime(iso?: string | null) {
  if (!iso) return '--'
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return iso
  return d
    .toLocaleString('zh-CN', {
      hour12: false,
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
    })
    .replace(/\//g, '-')
}

function formatFullDateTime(iso?: string | null) {
  if (!iso) return ''
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return iso
  return d
    .toLocaleString('zh-CN', {
      hour12: false,
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
    })
    .replace(/\//g, '-')
}

function toggleImportSort() {
  sortOrder.value = sortOrder.value === 'desc' ? 'asc' : 'desc'
  void loadAccounts()
}

function formatLocalDateInput(d: Date) {
  const y = d.getFullYear()
  const m = String(d.getMonth() + 1).padStart(2, '0')
  const day = String(d.getDate()).padStart(2, '0')
  return `${y}-${m}-${day}`
}

function buildImportDateParams(): { imported_from?: string; imported_to?: string } {
  const now = new Date()
  if (importPreset.value === '24h') {
    return { imported_from: new Date(now.getTime() - 24 * 3600 * 1000).toISOString() }
  }
  if (importPreset.value === 'today') {
    const start = new Date(now.getFullYear(), now.getMonth(), now.getDate(), 0, 0, 0, 0)
    return { imported_from: start.toISOString() }
  }
  if (importPreset.value === '3d') {
    const start = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 2, 0, 0, 0, 0)
    return { imported_from: start.toISOString() }
  }
  if (importPreset.value === '7d') {
    const start = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 6, 0, 0, 0, 0)
    return { imported_from: start.toISOString() }
  }
  const params: { imported_from?: string; imported_to?: string } = {}
  if (importDateFrom.value) {
    const [y, m, d] = importDateFrom.value.split('-').map(Number)
    if (y && m && d) params.imported_from = new Date(y, m - 1, d, 0, 0, 0, 0).toISOString()
  }
  if (importDateTo.value) {
    const [y, m, d] = importDateTo.value.split('-').map(Number)
    if (y && m && d) params.imported_to = new Date(y, m - 1, d, 23, 59, 59, 999).toISOString()
  }
  return params
}

function setImportPreset(val: 'all' | 'today' | '24h' | '3d' | '7d') {
  importPreset.value = val
  const now = new Date()
  if (val === 'all' || val === '24h') {
    importDateFrom.value = ''
    importDateTo.value = ''
  } else if (val === 'today') {
    const today = formatLocalDateInput(now)
    importDateFrom.value = today
    importDateTo.value = today
  } else if (val === '3d') {
    const start = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 2)
    importDateFrom.value = formatLocalDateInput(start)
    importDateTo.value = formatLocalDateInput(now)
  } else if (val === '7d') {
    const start = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 6)
    importDateFrom.value = formatLocalDateInput(start)
    importDateTo.value = formatLocalDateInput(now)
  }
  void loadAccounts()
}

function onCustomDateChange() {
  importPreset.value = importDateFrom.value || importDateTo.value ? 'custom' : 'all'
  void loadAccounts()
}

function clearImportDateFilter() {
  importPreset.value = 'all'
  importDateFrom.value = ''
  importDateTo.value = ''
  void loadAccounts()
}

function formatRemaining(sec: number | null) {
  if (sec === null || sec === undefined) return '无有效期'
  if (sec <= 0) return '已过期'
  const d = Math.floor(sec / 86400)
  const h = Math.floor((sec % 86400) / 3600)
  const m = Math.floor((sec % 3600) / 60)
  if (d > 0) return `剩 ${d}天 ${h}小时`
  if (h > 0) return `剩 ${h}小时 ${m}分`
  return `剩 ${m}分钟`
}

function formatBytes(bytes?: number) {
  const n = Number(bytes || 0)
  if (n < 1024) return `${n} B`
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`
  return `${(n / (1024 * 1024)).toFixed(2)} MB`
}

function statusLabel(st: string) {
  const map: Record<string, string> = {
    active: '有效',
    expiring: '即将过期',
    expired: '已过期',
    pending: '待登录',
    error: '异常',
    refreshing: '处理中',
  }
  return map[st] || st
}

function statusTone(st: string): 'success' | 'warning' | 'danger' | 'info' | 'muted' {
  if (st === 'active') return 'success'
  if (st === 'expiring') return 'warning'
  if (st === 'expired' || st === 'error') return 'danger'
  if (st === 'refreshing') return 'info'
  return 'muted'
}

async function copyText(text: string, label = '内容') {
  if (!text) {
    toast.warning(`没有可复制的${label}`)
    return
  }
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text)
    } else {
      const ta = document.createElement('textarea')
      ta.value = text
      ta.style.cssText = 'position:fixed;left:-9999px;top:-9999px;'
      document.body.appendChild(ta)
      ta.select()
      document.execCommand('copy')
      ta.remove()
    }
    toast.success(`${label}已复制`)
  } catch (e: any) {
    toast.error(`复制失败: ${e?.message || e}`)
  }
}

// ── Loaders ──────────────────────────────────────────────────────────────────

async function loadOverview() {
  overview.value = await st2atApi.getOverview()
}

async function loadAccounts() {
  const dateParams = buildImportDateParams()
  const res = await st2atApi.listAccounts({
    search: searchText.value.trim(),
    status: statusFilter.value,
    sort_by: 'created_at',
    sort_order: sortOrder.value,
    ...dateParams,
  })
  accounts.value = res.items || []
  const visibleIds = new Set(accounts.value.map(a => a.id))
  selectedIds.value = selectedIds.value.filter(id => visibleIds.has(id))
}

async function loadProxies(showMsg = false) {
  const res = await st2atApi.listProxies()
  proxies.value = res.nodes || []
  proxyMeta.group = res.group || 'REGISTER-ALL'
  proxyMeta.selected = res.selected || ''
  proxyMeta.error = res.error || ''
  if (showMsg) toast.success('代理列表已刷新')
}

async function loadSettings() {
  const s = await st2atApi.getSettings()
  settingsForm.auto_refresh_enabled = !!s.auto_refresh_enabled
  settingsForm.refresh_check_interval_sec = s.refresh_check_interval_sec || 300
  settingsForm.refresh_before_expiry_min = s.refresh_before_expiry_min || 7200
  settingsForm.batch_concurrency = s.batch_concurrency || 5
  settingsForm.fallback_relogin = !!s.fallback_relogin
  settingsForm.auto_sync_grok = !!s.auto_sync_grok
  settingsForm.grok_api_url = s.grok_api_url || ''
  settingsForm.grok_api_token = ''
  settingsForm.grok_api_token_configured = !!s.grok_api_token_configured
  settingsForm.proxy_strategy = s.proxy_strategy || 'least_used'
  settingsForm.max_proxy_retries = s.max_proxy_retries || 3
}

async function loadBackupConfig() {
  const c = await st2atApi.getBackupConfig()
  backupConfig.value = c
  backupForm.enabled = !!c.enabled
  backupForm.url = c.url || ''
  backupForm.username = c.username || ''
  backupForm.password = ''
  backupForm.remote_dir = c.remote_dir || '/st2at-backups'
  backupForm.verify_tls = c.verify_tls !== false
  backupForm.use_proxy = !!c.use_proxy
  backupForm.encrypt_enabled = c.encrypt_enabled !== false
  backupForm.encrypt_password = ''
  showEncPassword.value = false
  backupForm.interval_min = c.interval_min || 360
  backupForm.on_change_enabled = c.on_change_enabled !== false
  backupForm.skip_if_unchanged = c.skip_if_unchanged !== false
  backupForm.retention_count = c.retention_count || 20
  backupForm.retention_days = c.retention_days ?? 30
}

async function loadBackupLists(showMsg = false) {
  const [rem, loc] = await Promise.all([
    st2atApi.listRemoteBackups(),
    st2atApi.listSnapshots(),
  ])
  remoteConfigured.value = !!rem.configured
  remoteBackups.value = rem.items || []
  remoteTotalSize.value = rem.total_size || 0
  remoteError.value = rem.error || ''
  localSnapshots.value = loc.items || []
  if (showMsg) toast.success('备份列表已刷新')
}

async function loadLogs() {
  const res = await st2atApi.listLogs({ limit: 150, action: logActionFilter.value })
  logs.value = res.items || []
}

async function refreshAllData(showMsg = false) {
  refreshingPage.value = true
  try {
    await Promise.all([loadOverview(), loadProxies(), loadAccounts()])
    if (activeTab.value === 'settings') await loadSettings()
    if (activeTab.value === 'backup') await Promise.all([loadBackupConfig(), loadBackupLists(false)])
    if (activeTab.value === 'logs') await loadLogs()
    if (showMsg) toast.success('数据已刷新')
  } catch (e: any) {
    toast.error(e?.message || '刷新失败')
  } finally {
    refreshingPage.value = false
  }
}

watch(activeTab, (tab) => {
  if (tab === 'proxies') void loadProxies()
  if (tab === 'settings') void loadSettings()
  if (tab === 'backup') void Promise.all([loadBackupConfig(), loadBackupLists(false)])
  if (tab === 'logs') void loadLogs()
})

// ── Account Actions ──────────────────────────────────────────────────────────

function setStatusFilter(val: string) {
  statusFilter.value = val
  void loadAccounts()
}

function toggleSelectAll(checked: boolean) {
  selectedIds.value = checked ? accounts.value.map(a => a.id) : []
}

function toggleSelectOne(id: number, checked: boolean) {
  if (checked && !selectedIds.value.includes(id)) selectedIds.value.push(id)
  if (!checked) selectedIds.value = selectedIds.value.filter(x => x !== id)
}

function copyAccountCreds(acc: St2atAccount) {
  void copyText(`${acc.email}----${acc.password || ''}----${acc.totp_secret || ''}`, '账密')
}

async function assignNode(id: number, node: string) {
  try {
    await st2atApi.updateAccount(id, { assigned_node: node })
    toast.success(node ? `已绑定节点: ${node}` : '已切换为自动分配')
    void loadOverview()
  } catch (e: any) {
    toast.error(e?.message || '更新失败')
  }
}

async function toggleAccountAuto(id: number, enabled: boolean) {
  try {
    await st2atApi.updateAccount(id, { auto_refresh: enabled })
    toast.info(enabled ? '已开启该账号自动刷新' : '已暂停该账号自动刷新')
  } catch (e: any) {
    toast.error(e?.message || '操作失败')
    void loadAccounts()
  }
}

async function refreshOne(id: number) {
  busyAccountId.value = id
  try {
    const res = await st2atApi.refreshAccount(id)
    if (res.ok) {
      toast.success(`${res.mode === 'relogin' ? 'ST 失效已自动重登' : 'AT 刷新成功'}（${res.proxy_used || '默认'}）`)
    } else {
      toast.error(res.error || '刷新失败')
    }
  } catch (e: any) {
    toast.error(e?.message || '刷新异常')
  } finally {
    busyAccountId.value = null
    await Promise.all([loadAccounts(), loadOverview()])
  }
}

async function loginOne(id: number) {
  busyAccountId.value = id
  try {
    const res = await st2atApi.loginAccount(id)
    if (res.ok) toast.success(`登录成功并已同步号池（${res.proxy_used || '默认'}）`)
    else toast.error(res.error || '登录失败')
  } catch (e: any) {
    toast.error(e?.message || '登录异常')
  } finally {
    busyAccountId.value = null
    await Promise.all([loadAccounts(), loadOverview()])
  }
}

async function syncOne(id: number) {
  busyAccountId.value = id
  try {
    const res = await st2atApi.syncAccount(id)
    if (res.ok) toast.success(res.message || '已同步到本机号池')
    else toast.error(res.error || res.message || '同步失败')
  } catch (e: any) {
    toast.error(e?.message || '同步异常')
  } finally {
    busyAccountId.value = null
    void loadAccounts()
  }
}

async function deleteOne(acc: St2atAccount) {
  const ok = await confirmDialog.ask({
    title: '删除账号',
    message: `确定从 SQLite 账号库删除 ${acc.email} 吗？`,
    confirmText: '确认删除',
  })
  if (!ok) return
  try {
    await st2atApi.deleteAccount(acc.id)
    selectedIds.value = selectedIds.value.filter(x => x !== acc.id)
    toast.success('账号已删除')
    await Promise.all([loadAccounts(), loadOverview()])
  } catch (e: any) {
    toast.error(e?.message || '删除失败')
  }
}

async function batchDelete() {
  const ok = await confirmDialog.ask({
    title: '批量删除账号',
    message: `确定删除选中的 ${selectedIds.value.length} 个账号吗？`,
    confirmText: '确认删除',
  })
  if (!ok) return
  try {
    const res = await st2atApi.batchDelete(selectedIds.value)
    selectedIds.value = []
    toast.success(`已删除 ${res.deleted} 个账号`)
    await Promise.all([loadAccounts(), loadOverview()])
  } catch (e: any) {
    toast.error(e?.message || '批量删除失败')
  }
}

function startJobPolling(job: St2atJob, title: string) {
  activeJob.value = job
  jobTitle.value = title
  if (jobTimer) clearInterval(jobTimer)
  jobTimer = setInterval(async () => {
    if (!activeJob.value) return
    try {
      const latest = await st2atApi.getJob(activeJob.value.id)
      activeJob.value = latest
      await Promise.all([loadAccounts(), loadOverview()])
      if (latest.status === 'completed') {
        if (jobTimer) clearInterval(jobTimer)
        jobTimer = null
        toast.info(`${title} 完成：成功 ${latest.succeeded}，失败 ${latest.failed}`)
      }
    } catch {
      if (jobTimer) clearInterval(jobTimer)
      jobTimer = null
    }
  }, 2000)
}

async function triggerRefreshAll() {
  const res = await st2atApi.refreshAll()
  if (res.job) startJobPolling(res.job, '全局刷新 AT')
  else toast.info(res.message || '暂无可刷新账号')
}

async function triggerLoginPending() {
  const res = await st2atApi.loginPending()
  if (res.job) startJobPolling(res.job, '登录待处理账号')
  else toast.info(res.message || '暂无待登录账号')
}

async function batchRun(kind: 'refresh' | 'login') {
  const ids = [...selectedIds.value]
  if (!ids.length) return
  const res = kind === 'login' ? await st2atApi.loginPending(ids) : await st2atApi.refreshAll(ids)
  if (res.job) startJobPolling(res.job, kind === 'login' ? `批量重登 (${ids.length})` : `批量刷新 (${ids.length})`)
}

function openImportModal() {
  importForm.text = ''
  isImportOpen.value = true
}

async function submitImport() {
  if (!importForm.text.trim()) {
    toast.warning('请先粘贴账号内容')
    return
  }
  submittingImport.value = true
  try {
    const res = await st2atApi.importAccounts({ ...importForm })
    isImportOpen.value = false
    toast.success(`导入完成：新增 ${res.created}，更新 ${res.updated}`)
    await Promise.all([loadAccounts(), loadOverview()])
    if (res.job) startJobPolling(res.job, `导入后自动登录 (${res.job.total})`)
  } catch (e: any) {
    toast.error(e?.message || '导入失败')
  } finally {
    submittingImport.value = false
  }
}

async function importFromPool() {
  importingPool.value = true
  try {
    const res = await st2atApi.importFromPool()
    toast.success(`同步完成：新增 ${res.created}，更新 ${res.updated}`)
    await Promise.all([loadAccounts(), loadOverview()])
  } catch (e: any) {
    toast.error(e?.message || '同步失败')
  } finally {
    importingPool.value = false
  }
}

function openEditModal(acc: St2atAccount) {
  editForm.id = acc.id
  editForm.email = acc.email
  editForm.password = acc.password || ''
  editForm.totp_secret = acc.totp_secret || ''
  editForm.workspace_id = acc.workspace_id || ''
  editForm.proxy_region = acc.proxy_region || 'JP'
  editForm.custom_proxy = acc.custom_proxy || ''
  editForm.session_token = acc.session_token || ''
  isEditOpen.value = true
}

async function saveEdit() {
  savingEdit.value = true
  try {
    await st2atApi.updateAccount(editForm.id, {
      password: editForm.password,
      totp_secret: editForm.totp_secret,
      workspace_id: editForm.workspace_id,
      proxy_region: editForm.proxy_region,
      custom_proxy: editForm.custom_proxy,
      session_token: editForm.session_token,
    })
    isEditOpen.value = false
    toast.success('账号已更新')
    await loadAccounts()
  } catch (e: any) {
    toast.error(e?.message || '保存失败')
  } finally {
    savingEdit.value = false
  }
}

async function openExportModal(selectedOnly: boolean) {
  exportTitle.value = selectedOnly ? `导出选中账号 (${selectedIds.value.length})` : '导出全部账号 JSON'
  exportJsonText.value = '加载中...'
  isExportOpen.value = true
  try {
    const data = await st2atApi.exportAccounts(selectedOnly ? selectedIds.value : [])
    exportJsonText.value = JSON.stringify(data, null, 2)
  } catch (e: any) {
    exportJsonText.value = `导出失败: ${e?.message || e}`
  }
}

function downloadExportJson() {
  const blob = new Blob([exportJsonText.value], { type: 'application/json' })
  const a = document.createElement('a')
  a.href = URL.createObjectURL(blob)
  a.download = `st2at-accounts-${new Date().toISOString().slice(0, 10)}.json`
  a.click()
  URL.revokeObjectURL(a.href)
}

// ── Proxy Actions ────────────────────────────────────────────────────────────

async function testProxies() {
  testingProxies.value = true
  try {
    const res = await st2atApi.testProxies()
    toast.success(`测速完成，共响应 ${res.tested} 个节点`)
    await Promise.all([loadProxies(), loadOverview()])
  } catch (e: any) {
    toast.error(e?.message || '测速失败')
  } finally {
    testingProxies.value = false
  }
}

async function rebalanceProxies() {
  rebalancing.value = true
  try {
    const res = await st2atApi.rebalanceProxies()
    toast.success(`均衡分配完成：更新 ${res.assigned} 个账号`)
    await Promise.all([loadProxies(), loadAccounts(), loadOverview()])
  } catch (e: any) {
    toast.error(e?.message || '分配失败')
  } finally {
    rebalancing.value = false
  }
}

async function activateProxy(node: string) {
  try {
    await st2atApi.activateProxy(node)
    toast.success(`已切换出口节点: ${node}`)
    await Promise.all([loadProxies(), loadOverview()])
  } catch (e: any) {
    toast.error(e?.message || '切换失败')
  }
}

async function clearCooldowns() {
  await st2atApi.clearProxyCooldowns()
  toast.success('已清除冷却状态')
  void loadProxies()
}

// ── Settings Actions ─────────────────────────────────────────────────────────

async function quickToggleAutoRefresh(enabled: boolean) {
  try {
    await st2atApi.updateSettings({ auto_refresh_enabled: enabled })
    toast.success(enabled ? '后台自动刷新已开启' : '后台自动刷新已暂停')
    await loadOverview()
  } catch (e: any) {
    toast.error(e?.message || '切换失败')
  }
}

async function saveSettings() {
  savingSettings.value = true
  try {
    const payload: Record<string, unknown> = {
      auto_refresh_enabled: settingsForm.auto_refresh_enabled,
      refresh_check_interval_sec: settingsForm.refresh_check_interval_sec,
      refresh_before_expiry_min: settingsForm.refresh_before_expiry_min,
      batch_concurrency: settingsForm.batch_concurrency,
      fallback_relogin: settingsForm.fallback_relogin,
      auto_sync_grok: settingsForm.auto_sync_grok,
      grok_api_url: settingsForm.grok_api_url.trim(),
      proxy_strategy: settingsForm.proxy_strategy,
      max_proxy_retries: settingsForm.max_proxy_retries,
    }
    if (settingsForm.grok_api_token.trim()) payload.grok_api_token = settingsForm.grok_api_token.trim()
    await st2atApi.updateSettings(payload)
    toast.success('配置已保存并立即生效')
    await Promise.all([loadSettings(), loadOverview()])
  } catch (e: any) {
    toast.error(e?.message || '保存失败')
  } finally {
    savingSettings.value = false
  }
}

// ── WebDAV Backup Actions ────────────────────────────────────────────────────

function applyDavPreset(key: string) {
  const p = DAV_PRESETS[key]
  if (!p) return
  backupForm.url = p.url
  if (!backupForm.remote_dir.trim()) backupForm.remote_dir = p.dir
  backupForm.use_proxy = p.useProxy
  backupForm.verify_tls = p.verifyTls
  davPresetTip.value = p.tip
}

function generateEncPassword() {
  const chars = 'ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789!@#$%^&*'
  const arr = new Uint8Array(24)
  crypto.getRandomValues(arr)
  const pw = Array.from(arr, x => chars[x % chars.length]).join('')
  backupForm.encrypt_password = pw
  showEncPassword.value = true
  void copyText(pw, '随机加密口令（请妥善保存）')
}

async function saveBackupConfig() {
  savingBackup.value = true
  try {
    const payload: Record<string, unknown> = {
      enabled: backupForm.enabled,
      url: backupForm.url.trim(),
      username: backupForm.username.trim(),
      remote_dir: backupForm.remote_dir.trim() || '/st2at-backups',
      verify_tls: backupForm.verify_tls,
      use_proxy: backupForm.use_proxy,
      encrypt_enabled: backupForm.encrypt_enabled,
      interval_min: backupForm.interval_min,
      on_change_enabled: backupForm.on_change_enabled,
      skip_if_unchanged: backupForm.skip_if_unchanged,
      retention_count: backupForm.retention_count,
      retention_days: backupForm.retention_days,
    }
    if (backupForm.password) payload.password = backupForm.password
    if (backupForm.encrypt_password) payload.encrypt_password = backupForm.encrypt_password
    await st2atApi.updateBackupConfig(payload)
    toast.success('WebDAV 备份配置已保存')
    await Promise.all([loadBackupConfig(), loadBackupLists(false), loadOverview()])
  } catch (e: any) {
    toast.error(e?.message || '保存失败')
  } finally {
    savingBackup.value = false
  }
}

async function testWebDAV() {
  testingBackup.value = true
  try {
    const payload: Record<string, unknown> = {
      url: backupForm.url.trim() || undefined,
      username: backupForm.username.trim(),
      remote_dir: backupForm.remote_dir.trim() || '/st2at-backups',
      verify_tls: backupForm.verify_tls,
      use_proxy: backupForm.use_proxy,
    }
    if (backupForm.password) payload.password = backupForm.password
    const res = await st2atApi.testBackup(payload)
    davTestResult.value = res
    if (res.ok) toast.success(`WebDAV 连接测试通过 (${res.latency_ms}ms)`)
    else toast.error(res.error || 'WebDAV 连接失败')
  } catch (e: any) {
    toast.error(e?.message || '诊断异常')
  } finally {
    testingBackup.value = false
  }
}

async function runBackupNow() {
  runningBackup.value = true
  try {
    const res = await st2atApi.runBackup()
    if (res.ok) {
      toast.success(res.message || '云端备份成功')
      await Promise.all([loadBackupConfig(), loadBackupLists(false), loadOverview()])
    } else {
      toast.error(res.error || '备份失败')
    }
  } catch (e: any) {
    toast.error(e?.message || '备份异常')
  } finally {
    runningBackup.value = false
  }
}

async function downloadRemote(filename: string) {
  try {
    const blob = await st2atApi.downloadRemoteBackupBlob(filename)
    const a = document.createElement('a')
    a.href = URL.createObjectURL(blob)
    a.download = filename
    a.click()
    URL.revokeObjectURL(a.href)
    toast.success(`开始下载 ${filename}`)
  } catch (e: any) {
    toast.error(`下载失败: ${e?.message || e}`)
  }
}

async function deleteRemote(filename: string) {
  const ok = await confirmDialog.ask({
    title: '删除云端备份',
    message: `确定从 WebDAV 删除 ${filename} 吗？`,
    confirmText: '确认删除',
  })
  if (!ok) return
  try {
    await st2atApi.deleteRemoteBackup(filename)
    toast.success('已删除云端备份')
    await loadBackupLists(false)
  } catch (e: any) {
    toast.error(e?.message || '删除失败')
  }
}

function openRestoreModal(item: RemoteBackupItem) {
  restoreTarget.value = item
  restorePassword.value = ''
  restoreManifest.value = null
  isRestoreOpen.value = true
}

async function inspectRestoreTarget() {
  if (!restoreTarget.value) return
  inspectingRestore.value = true
  try {
    const res = await st2atApi.inspectRemoteBackup(restoreTarget.value.filename, restorePassword.value)
    restoreManifest.value = res.manifest
    toast.success('预检通过，可安全恢复')
  } catch (e: any) {
    toast.error(e?.message || '预检失败')
  } finally {
    inspectingRestore.value = false
  }
}

async function confirmRestore() {
  if (!restoreTarget.value) return
  restoringBackup.value = true
  try {
    const res = await st2atApi.restoreRemoteBackup(restoreTarget.value.filename, restorePassword.value)
    isRestoreOpen.value = false
    toast.success(`已恢复 ${res.restored_accounts} 个账号（恢复前快照: ${res.pre_restore_snapshot}）`)
    await Promise.all([refreshAllData(false), loadBackupLists(false)])
  } catch (e: any) {
    toast.error(e?.message || '恢复失败')
  } finally {
    restoringBackup.value = false
  }
}

async function createLocalSnapshotNow() {
  try {
    const res = await st2atApi.createSnapshot('manual')
    toast.success(`已创建本地快照 ${res.snapshot.filename}`)
    await loadBackupLists(false)
  } catch (e: any) {
    toast.error(e?.message || '创建快照失败')
  }
}

async function restoreSnapshot(filename: string) {
  const ok = await confirmDialog.ask({
    title: '回滚本地快照',
    message: `确定将 SQLite 数据库回滚到 ${filename} 吗？（回滚前会自动保留当前快照）`,
    confirmText: '确认回滚',
  })
  if (!ok) return
  try {
    const res = await st2atApi.restoreSnapshot(filename)
    toast.success(`回滚成功，当前共 ${res.restored_accounts} 个账号`)
    await Promise.all([refreshAllData(false), loadBackupLists(false)])
  } catch (e: any) {
    toast.error(e?.message || '回滚失败')
  }
}

async function deleteSnapshot(filename: string) {
  const ok = await confirmDialog.ask({
    title: '删除本地快照',
    message: `确定删除本地快照 ${filename} 吗？`,
    confirmText: '确认删除',
  })
  if (!ok) return
  try {
    await st2atApi.deleteSnapshot(filename)
    toast.success('已删除本地快照')
    await loadBackupLists(false)
  } catch (e: any) {
    toast.error(e?.message || '删除失败')
  }
}

onMounted(() => {
  void refreshAllData(false)
})

onBeforeUnmount(() => {
  if (jobTimer) clearInterval(jobTimer)
})
</script>
