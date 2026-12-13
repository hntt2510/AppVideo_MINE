/**
 * Insights & Performance Vue 3 Mixin (Tab: 📊 Insights & Hiệu Suất)
 * Aggregates cross-platform Insights from AutoPub NestJS /api/insights/*
 * (Facebook Pages/Reels/Videos, Threads, YouTube) and exports 08_Analytics snapshot to Drive.
 */
(function () {
  window.InsightsMixin = {
    data() {
      return {
        insights: {
          loading: false,
          syncing: false,
          syncingAccountId: '',
          syncProgressText: '',
          exportingDrive: false,
          error: '',
          days: 28,
          platform: 'ALL',
          accountId: '',
          postSort: 'views',
          search: '',
          overview: null,
          lastSyncReport: null
        }
      };
    },

    computed: {
      insightsMaxTrendViews() {
        const rows = (this.insights.overview && this.insights.overview.trend) || [];
        let maxVal = 1;
        for (const r of rows) {
          const val = Math.max(Number(r.views || 0), Number(r.reach || 0));
          if (val > maxVal) maxVal = val;
        }
        return maxVal;
      },

      insightsMaxHourViews() {
        const rows = (this.insights.overview && this.insights.overview.bestHours) || [];
        let maxVal = 1;
        for (const h of rows) {
          const val = Number(h.avgViews || 0);
          if (val > maxVal) maxVal = val;
        }
        return maxVal;
      },

      insightsFilteredAccounts() {
        const rows = (this.insights.overview && this.insights.overview.accounts) || [];
        return rows.filter((a) => {
          if (this.insights.platform && this.insights.platform !== 'ALL') {
            if (String(a.platform || '').toUpperCase() !== this.insights.platform) return false;
          }
          if (this.insights.accountId && a.id !== this.insights.accountId) return false;
          return true;
        });
      },

      insightsFilteredPosts() {
        const rows = (this.insights.overview && this.insights.overview.topPosts) || [];
        const q = String(this.insights.search || '').trim().toLowerCase();
        return rows
          .filter((p) => {
            if (this.insights.platform && this.insights.platform !== 'ALL') {
              if (String(p.platform || '').toUpperCase() !== this.insights.platform) return false;
            }
            if (this.insights.accountId && p.socialAccountId !== this.insights.accountId) return false;
            if (q) {
              const hay = `${p.title || ''} ${p.accountName || ''} ${p.externalPostId || ''}`.toLowerCase();
              if (!hay.includes(q)) return false;
            }
            return true;
          })
          .map((p) => ({
            ...p,
            externalPostUrl: this.normalizeInsightPostUrl(p.externalPostUrl, p.platform, p.externalPostId)
          }));
      }
    },

    methods: {
      normalizeInsightPostUrl(rawUrl, platform, externalPostId) {
        const u = String(rawUrl || '').trim();
        const plat = String(platform || '').toUpperCase();
        const base = plat === 'THREADS'
          ? 'https://www.threads.com'
          : plat === 'YOUTUBE'
            ? 'https://www.youtube.com'
            : 'https://www.facebook.com';
        if (u) {
          if (/^https?:\/\//i.test(u)) return u;
          if (u.startsWith('//')) return `https:${u}`;
          if (u.startsWith('/')) return `${base}${u}`;
          if (/^[a-z0-9.-]+\.[a-z]{2,}\//i.test(u)) return `https://${u}`;
        }
        const pid = String(externalPostId || '').trim();
        if (plat === 'FACEBOOK' && pid) return `https://www.facebook.com/${pid}`;
        if (plat === 'YOUTUBE' && pid) return `https://www.youtube.com/watch?v=${pid}`;
        return u;
      },
      async loadInsightsOverview() {
        this.insights.loading = true;
        this.insights.error = '';
        try {
          if (this.autopub && (!this.autopub.accounts || !this.autopub.accounts.length) && typeof this.apLoadAccounts === 'function') {
            this.apLoadAccounts().catch(() => {});
          }
          const qs = new URLSearchParams({
            days: String(this.insights.days || 28),
            platform: String(this.insights.platform || 'ALL'),
            accountId: String(this.insights.accountId || ''),
            postSort: String(this.insights.postSort || 'views'),
            search: String(this.insights.search || '')
          });
          const data = await this.apFetch(`insights/overview?${qs.toString()}`);
          this.insights.overview = data;
        } catch (err) {
          this.insights.error = err && err.message ? err.message : 'Không tải được dữ liệu Insights từ AutoPub Backend.';
        } finally {
          this.insights.loading = false;
        }
      },

      async syncInsightsNow(accountId = '') {
        if (this.insights.syncing) return;
        this.insights.syncing = true;
        this.insights.syncingAccountId = accountId || '';
        this.insights.syncProgressText = '';
        this.insights.error = '';
        try {
          const days = Number(this.insights.days) || 28;
          const selectedId = accountId || this.insights.accountId || '';
          let targets = [];
          if (!selectedId) {
            const fromOverview = this.insightsFilteredAccounts || [];
            if (fromOverview.length) {
              targets = fromOverview;
            } else if (this.autopub && Array.isArray(this.autopub.accounts)) {
              targets = this.autopub.accounts.filter((a) => {
                if (!this.insights.platform || this.insights.platform === 'ALL') return true;
                return String(a.platform || '').toUpperCase() === this.insights.platform;
              });
            }
          }

          if (!selectedId && targets.length > 1) {
            let syncedAccounts = 0;
            let failedAccounts = 0;
            let totalPostsSynced = 0;
            const results = [];
            let done = 0;

            for (let i = 0; i < targets.length; i += 2) {
              const chunk = targets.slice(i, i + 2);
              const label = chunk.map((a) => a.accountName || a.platform).join(', ');
              this.insights.syncProgressText = `Đang sync ${Math.min(done + chunk.length, targets.length)}/${targets.length} (${label})...`;
              const chunkRes = await Promise.all(
                chunk.map(async (acc) => {
                  try {
                    const r = await this.apFetch('insights/sync', {
                      method: 'POST',
                      body: JSON.stringify({
                        accountId: acc.id,
                        platform: acc.platform,
                        days,
                        skipOverview: true
                      })
                    });
                    return { ok: true, r };
                  } catch (err) {
                    return { ok: false, err, acc };
                  }
                })
              );
              for (const item of chunkRes) {
                done += 1;
                if (item.ok && item.r) {
                  syncedAccounts += Number(item.r.syncedAccounts || 0);
                  failedAccounts += Number(item.r.failedAccounts || 0);
                  totalPostsSynced += Number(item.r.totalPostsSynced || 0);
                  if (Array.isArray(item.r.results)) results.push(...item.r.results);
                } else {
                  failedAccounts += 1;
                }
              }
            }

            this.insights.syncProgressText = 'Đang tổng hợp bảng Insights...';
            await this.loadInsightsOverview();
            const report = { syncedAccounts, failedAccounts, totalPostsSynced, results };
            this.insights.lastSyncReport = report;
            if (typeof this.notify === 'function') {
              this.notify(
                `✅ Đã đồng bộ ${syncedAccounts}/${targets.length} kênh • ${totalPostsSynced} bài đăng Insights`,
                failedAccounts > 0 && syncedAccounts === 0 ? 'error' : 'success'
              );
            }
            return;
          }

          const res = await this.apFetch('insights/sync', {
            method: 'POST',
            body: JSON.stringify({
              accountId: selectedId || undefined,
              platform: this.insights.platform || 'ALL',
              days
            })
          });
          this.insights.lastSyncReport = res;
          if (res && res.overview) {
            this.insights.overview = res.overview;
          } else {
            await this.loadInsightsOverview();
          }
          if (typeof this.notify === 'function') {
            this.notify(
              `✅ Đã đồng bộ ${res?.syncedAccounts || 0} kênh • ${res?.totalPostsSynced || 0} bài đăng Insights`,
              'success'
            );
          }
        } catch (err) {
          const msg = err && err.message ? err.message : 'Đồng bộ Insights thất bại';
          this.insights.error = msg;
          if (typeof this.notify === 'function') {
            this.notify(`⚠️ ${msg}`, 'error');
          }
        } finally {
          this.insights.syncing = false;
          this.insights.syncingAccountId = '';
          this.insights.syncProgressText = '';
        }
      },

      async exportInsightsToDrive() {
        if (this.insights.exportingDrive) return;
        if (this.autopub && this.autopub.standalone) {
          if (typeof this.notify === 'function') {
            this.notify('ℹ️ Tính năng xuất Google Drive 08_Analytics chạy từ Studio PC (localhost:5000).', 'warning');
          }
          return;
        }
        this.insights.exportingDrive = true;
        try {
          if (!this.insights.overview) {
            await this.loadInsightsOverview();
          }
          const headers = { 'Content-Type': 'application/json' };
          if (this.autopub && this.autopub.token) {
            headers['Authorization'] = `Bearer ${this.autopub.token}`;
          }
          const res = await fetch('/api/insights/export_drive', {
            method: 'POST',
            headers,
            body: JSON.stringify({
              snapshot: this.insights.overview,
              token: (this.autopub && this.autopub.token) || ''
            })
          });
          const data = await res.json();
          if (!res.ok || !data.success) {
            throw new Error(data.error || `HTTP ${res.status}`);
          }
          if (typeof this.notify === 'function') {
            this.notify(`☁️ Đã lưu ${data.file_name || 'insights_snapshot.json'} vào AI_WORKSPACE/08_Analytics!`, 'success');
          }
        } catch (err) {
          const msg = err && err.message ? err.message : 'Lỗi xuất snapshot lên Drive';
          if (typeof this.notify === 'function') {
            this.notify(`❌ ${msg}`, 'error');
          }
        } finally {
          this.insights.exportingDrive = false;
        }
      },

      insightsReconnectPlatform(platform) {
        this.currentTab = 'autopub';
        if (this.autopub) {
          this.autopub.subtab = 'accounts';
        }
        if (typeof this.loadAutopubAll === 'function') {
          this.loadAutopubAll();
        }
        if (typeof this.notify === 'function' && platform) {
          this.notify(`🔑 Hãy bấm Kết nối lại ${platform} để cấp đủ quyền Insights mới.`, 'info');
        }
      },

      formatInsightNum(n) {
        const val = Number(n || 0);
        if (!Number.isFinite(val)) return '0';
        if (Math.abs(val) >= 1_000_000) return (val / 1_000_000).toFixed(1).replace(/\.0$/, '') + 'M';
        if (Math.abs(val) >= 10_000) return (val / 1_000).toFixed(1).replace(/\.0$/, '') + 'K';
        return val.toLocaleString('vi-VN');
      },

      formatWatchMs(ms) {
        const val = Number(ms || 0);
        if (!val || val <= 0) return '—';
        const sec = val / 1000;
        if (sec < 60) return `${sec.toFixed(1)}s`;
        const m = Math.floor(sec / 60);
        const s = Math.round(sec % 60);
        return `${m}m${String(s).padStart(2, '0')}s`;
      },

      insightsHealthMeta(status) {
        const s = String(status || '').toUpperCase();
        if (s === 'GROWING') {
          return { label: '🟢 Tăng trưởng', badge: 'bg-emerald-500/15 text-emerald-400 border-emerald-500/30' };
        }
        if (s === 'WARNING_DROP') {
          return { label: '🔴 Tụt Reach', badge: 'bg-rose-500/15 text-rose-400 border-rose-500/30' };
        }
        if (s === 'NEEDS_SYNC') {
          return { label: '⚪ Chưa Sync', badge: 'bg-slate-500/15 text-slate-300 border-slate-500/30' };
        }
        return { label: '🔵 Ổn định', badge: 'bg-sky-500/15 text-sky-400 border-sky-500/30' };
      }
    }
  };
})();
