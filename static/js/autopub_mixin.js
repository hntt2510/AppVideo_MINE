/**
 * AutoPub Unified Vue 3 Mixin (Migrated 100% from client/ port 5173 into Video Studio port 5000)
 * Covers: Overview, Create Post (4-platform Live Preview + Studio Picker), Connected Accounts
 * (OAuth + Manual Token), Content Library, Media Library, Publishing Calendar, Publishing Queue,
 * Publishing History, Settings (OAuth DB + .env + Docs), and Workspace Auth (Login/Register/Demo).
 */
(function () {
  const DEMO_USER_ID = 'demo-user-id-00000000-0000-0000';

  function getStandaloneConfig() {
    if (typeof window !== 'undefined' && window.__AUTOPUB_CONFIG__ && window.__AUTOPUB_CONFIG__.apiUrl) {
      return window.__AUTOPUB_CONFIG__;
    }
    return null;
  }

  function readConfiguredApiUrl() {
    try {
      if (typeof window !== 'undefined') {
        const params = new URLSearchParams(window.location.search || '');
        const qp = params.get('api');
        if (qp && /^https?:\/\//i.test(qp)) {
          localStorage.setItem('autopub_api_url', qp.replace(/\/+$/, ''));
        }
      }
      const saved = typeof localStorage !== 'undefined' ? localStorage.getItem('autopub_api_url') : '';
      const cfg = getStandaloneConfig();
      if (cfg) {
        return (saved || cfg.apiUrl || 'http://127.0.0.1:3000/api').replace(/\/+$/, '');
      }
    } catch (e) { }
    const cfg = getStandaloneConfig();
    return ((cfg && cfg.apiUrl) || 'http://127.0.0.1:3000/api').replace(/\/+$/, '');
  }

  function readStoredUser() {
    try {
      const raw = localStorage.getItem('autopub_user');
      return raw ? JSON.parse(raw) : null;
    } catch (e) {
      return null;
    }
  }

  window.AutopubMixin = {
    data() {
      return {
        autopub: {
          subtab: 'accounts',
          standalone: Boolean(getStandaloneConfig()),
          online: false,
          dbReady: false,
          healthError: '',
          apiUrl: readConfiguredApiUrl(),
          loading: false,
          _healthCheckedAt: 0,
          _gdriveCheckedAt: 0,
          _localPrefsLoaded: false,

          // Auth
          token: (typeof localStorage !== 'undefined' && localStorage.getItem('autopub_token')) || '',
          user: typeof localStorage !== 'undefined' ? readStoredUser() : null,
          authModalOpen: false,
          authMode: 'login',
          authForm: { email: '', password: '', name: '' },
          authError: '',
          authLoading: false,

          // OAuth callback banner
          oauthBanner: null, // { type: 'success'|'error', title: '', message: '' }

          // Overview
          overview: {
            connectedAccounts: { total: 0, facebook: 0, youtube: 0, threads: 0, tiktok: 0 },
            publishing: { totalPublished: 0, scheduled: 0, failed: 0 }
          },
          recentActivity: [],
          upcomingQueue: [],

          // Accounts
          accounts: [],
          refreshingAccountId: '',
          connectModal: {
            open: false,
            platform: '',
            token: '',
            busy: false
          },

          // Proxy Pool (per-account routing + max 2 acc/platform/proxy cap)
          proxies: [],
          proxiesLoading: false,
          testingProxyId: '',
          assigningAccountId: '',
          proxyForm: {
            raw: '',
            label: '',
            protocol: 'http',
            ispType: 'residential_isp',
            maxAccountsPerPlatform: 2,
            bulkOpen: false,
            bulkText: '',
            busy: false
          },

          // Create Post
          createForm: {
            selectedPlatforms: ['FACEBOOK', 'THREADS', 'TIKTOK', 'YOUTUBE'],
            selectedAccountIds: [],
            title: '',
            caption: '',
            description: '',
            hashtags: '#video #trending #shorts',
            syncDescriptionWithCaption: true,
            isScheduled: false,
            scheduledAt: '',
            uploadedMedia: [], // [{ id, originalName, mimeType, fileSize, url, thumbnailUrl, isPendingImport }]
            previewTab: 'FACEBOOK',
            importingFileName: '',
            uploading: false,
            submitting: false
          },
          studioVideos: [],
          studioLoading: false,
          studioModalOpen: false,
          studioModalContext: 'create', // 'create' | 'media'
          studioFilterTab: 'UNPUBLISHED', // 'UNPUBLISHED' | 'PUBLISHED' | 'ALL'
          studioVaultFilter: 'all', // 'all' | 'threads' | 'reup'
          studioProfileFilter: 'all',
          hasAutoLoadedStudio: false,
          dripForm: {
            open: false,
            busy: false,
            vault: 'reup',
            profileSlug: 'default',
            timesText: '09:00, 18:00',
            startDate: '',
            selectedFiles: [],
            progressText: ''
          },

          // Content Library
          contents: [],
          contentStatusFilter: '',
          publishingContentId: '',

          // Google Drive Inventory
          gdriveStatus: {
            connected: false,
            email: null,
            folderId: null,
            folderName: 'App_Video_Rendered',
            loading: false
          },
          autoUploadDrive: false,
          deleteLocalAfterDrive: false,
          driveRetentionMode: 'keep_all',
          driveRetentionDays: 15,
          driveRetentionScope: 'pending_only',
          drivePrefsSaving: false,
          drivePrefsDirty: false,
          drivePrefsSavedAt: '',
          pushingPendingDrive: false,

          // Media Library
          mediaItems: [],
          mediaUploading: false,
          mediaPickerOpen: false,

          // Publishing Queue & Calendar & History
          queueTasks: [],
          calendarTasks: [],
          historyTasks: [],
          historyFilters: { platform: '', status: '' },
          retryingTaskId: '',
          cancellingTaskId: '',
          rescheduleModal: {
            open: false,
            task: null,
            scheduledAt: '',
            busy: false
          },

          // Settings
          platformConfigs: [],
          configDrafts: {}, // { FACEBOOK: { appId, appSecret, redirectUri }, ... }
          savingConfigPlatform: '',
          savedConfigPlatform: '',

          // Backward-compat quick form (kept harmless if anything references it)
          publishForm: { relVideo: '', title: '', caption: '', scheduledAt: '', accountIds: [] }
        }
      };
    },

    computed: {
      apFilteredStudioVideos() {
        let list = this.autopub.studioVideos || [];
        const vf = String(this.autopub.studioVaultFilter || 'all').toLowerCase();
        if (vf !== 'all') {
          list = list.filter(v => (v.vault || (String(v.fileName || '').startsWith('reup/') ? 'reup' : 'threads')) === vf);
        }
        const pf = String(this.autopub.studioProfileFilter || 'all');
        if (pf !== 'all') {
          list = list.filter(v => String(v.profileSlug || 'default') === pf);
        }
        if (this.autopub.studioFilterTab === 'UNPUBLISHED') return list.filter(v => !v.isPublished);
        if (this.autopub.studioFilterTab === 'PUBLISHED') return list.filter(v => v.isPublished);
        return list;
      },
      apStudioCounts() {
        const list = this.autopub.studioVideos || [];
        const pub = list.filter(v => v.isPublished).length;
        return { total: list.length, published: pub, unpublished: list.length - pub };
      },
      apAvailableTargetAccounts() {
        const plats = this.autopub.createForm.selectedPlatforms || [];
        return (this.autopub.accounts || []).filter(a => plats.includes(a.platform));
      },
      apCalendarGroups() {
        const groups = {};
        const list = (this.autopub.calendarTasks || [])
          .filter(t => t.scheduledAt)
          .slice()
          .sort((a, b) => new Date(a.scheduledAt) - new Date(b.scheduledAt));
        for (const t of list) {
          const d = new Date(t.scheduledAt);
          if (Number.isNaN(d.getTime())) continue;
          const y = d.getFullYear();
          const m = String(d.getMonth() + 1).padStart(2, '0');
          const day = String(d.getDate()).padStart(2, '0');
          const key = `${y}-${m}-${day}`;
          if (!groups[key]) groups[key] = [];
          groups[key].push(t);
        }
        return Object.keys(groups).sort().map(key => ({
          dateKey: key,
          label: new Date(key + 'T00:00:00').toLocaleDateString('vi-VN', {
            weekday: 'long', year: 'numeric', month: 'short', day: 'numeric'
          }),
          tasks: groups[key]
        }));
      },
      apValidCreateMedia() {
        return (this.autopub.createForm.uploadedMedia || []).filter(m => m && m.id && !m.isPendingImport);
      }
    },

    methods: {
      apOriginBase() {
        const base = String(this.autopub.apiUrl || 'http://127.0.0.1:3000/api').replace(/\/+$/, '');
        return base.endsWith('/api') ? base.slice(0, -4) : base;
      },

      apResolveMediaUrl(url) {
        const s = String(url || '').trim();
        if (!s) return '';
        if (/^https?:\/\//i.test(s) || s.startsWith('blob:') || s.startsWith('data:')) return s;
        if (this.autopub.standalone && (s.startsWith('/uploads/') || s.startsWith('/api/'))) {
          return this.apOriginBase() + s;
        }
        return s;
      },

      async apFetch(path, options = {}) {
        const cleanPath = String(path || '').replace(/^\/+/, '');
        const url = this.autopub.standalone
          ? `${String(this.autopub.apiUrl || '').replace(/\/+$/, '')}/${cleanPath}`
          : `/api/autopub/proxy/${cleanPath}`;
        const headers = Object.assign({}, options.headers || {});
        if (!this.autopub.standalone) {
          headers['x-user-id'] = DEMO_USER_ID;
        }
        if (this.autopub.token) {
          headers['Authorization'] = `Bearer ${this.autopub.token}`;
        }
        if (!(options.body instanceof FormData) && options.body && !headers['Content-Type']) {
          headers['Content-Type'] = 'application/json';
        }
        const res = await fetch(url, { ...options, headers });
        const text = await res.text();
        let data = null;
        try {
          data = text ? JSON.parse(text) : null;
        } catch (e) {
          data = { message: text };
        }
        if (!res.ok) {
          const msg = (data && (data.message || data.error)) || `HTTP ${res.status}`;
          const finalMsg = Array.isArray(msg) ? msg.join(', ') : String(msg);
          if (res.status === 401 && !cleanPath.startsWith('auth/')) {
            if (this.autopub.token && typeof localStorage !== 'undefined') {
              localStorage.removeItem('autopub_token');
              localStorage.removeItem('autopub_user');
              this.autopub.token = '';
              this.autopub.user = null;
            }
            this.autopub.authMode = 'login';
            this.autopub.authError = 'Phiên đăng nhập chưa có hoặc đã hết hạn. Vui lòng đăng nhập tài khoản AutoPub.';
            this.autopub.authModalOpen = true;
          }
          throw new Error(finalMsg);
        }
        return data;
      },

      apPlatformMeta(platform) {
        const p = String(platform || '').toUpperCase();
        if (p === 'FACEBOOK') return { label: 'Facebook', short: 'FB', icon: 'f', bg: 'bg-[#1877F2] text-white', badge: 'bg-blue-500/15 text-blue-600' };
        if (p === 'YOUTUBE') return { label: 'YouTube', short: 'YT', icon: '▶', bg: 'bg-[#FF0000] text-white', badge: 'bg-red-500/15 text-red-600' };
        if (p === 'THREADS') return { label: 'Threads', short: 'TH', icon: '@', bg: 'bg-slate-900 text-white', badge: 'bg-slate-700/20 text-slate-500' };
        if (p === 'TIKTOK') return { label: 'TikTok', short: 'TT', icon: '♪', bg: 'bg-black text-[#00f2fe]', badge: 'bg-pink-500/15 text-pink-600' };
        return { label: p || 'Social', short: p.slice(0, 2) || '??', icon: '•', bg: 'bg-slate-600 text-white', badge: 'bg-slate-500/15 text-slate-500' };
      },

      apStatusBadge(status) {
        const s = String(status || '').toUpperCase();
        if (s === 'PUBLISHED' || s === 'CONNECTED') return 'bg-emerald-500/15 text-emerald-600 border border-emerald-500/30';
        if (s === 'SCHEDULED' || s === 'PENDING') return 'bg-amber-500/15 text-amber-600 border border-amber-500/30';
        if (s === 'PARTIALLY_PUBLISHED' || s === 'PROCESSING') return 'bg-purple-500/15 text-purple-600 border border-purple-500/30';
        if (s === 'FAILED' || s === 'EXPIRED' || s === 'REVOKED' || s === 'CANCELLED') return 'bg-rose-500/15 text-rose-600 border border-rose-500/30';
        return 'bg-slate-500/15 text-slate-500 border border-slate-500/30';
      },

      apFormatDate(val) {
        if (!val) return '—';
        const d = new Date(val);
        return Number.isNaN(d.getTime()) ? String(val) : d.toLocaleString('vi-VN');
      },

      initAutopubFromUrl() {
        try {
          const params = new URLSearchParams(window.location.search || '');
          const tab = params.get('tab');
          const subtab = params.get('subtab');
          const status = params.get('status');
          const platform = params.get('platform');
          const message = params.get('message');
          if (tab === 'autopub' || status) {
            this.currentTab = 'autopub';
            if (subtab) this.autopub.subtab = subtab;
            else if (status) this.autopub.subtab = 'accounts';

            if (status === 'success') {
              const label = platform === 'google_drive' ? 'Google Drive' : (platform || 'tài khoản');
              this.autopub.oauthBanner = {
                type: 'success',
                title: 'Kết nối thành công',
                message: `🎉 Kết nối ${label} thành công!`
              };
            } else if (status === 'error') {
              const label = platform === 'google_drive' ? 'Google Drive' : (platform || 'tài khoản');
              this.autopub.oauthBanner = {
                type: 'error',
                title: 'Lỗi kết nối',
                message: message
                  ? decodeURIComponent(message)
                  : `Kết nối ${label} thất bại. Vui lòng kiểm tra quyền hoặc cấu hình OAuth.`
              };
            }
            if (window.history && window.history.replaceState) {
              window.history.replaceState({}, document.title, window.location.pathname);
            }
            this.loadAutopubAll();
          }
        } catch (e) { }
      },

      async openAutopub(subtab = 'overview', prefillItem = null) {
        this.currentTab = 'autopub';
        this.autopub.subtab = subtab || 'overview';
        await this.loadAutopubSubtab(this.autopub.subtab);
        if (prefillItem && prefillItem.rel_video) {
          this.autopub.subtab = 'create';
          await this.loadAutopubStudioVideos();
          const explicitIds = Array.isArray(prefillItem.targetAccountIds)
            ? prefillItem.targetAccountIds
            : (Array.isArray(prefillItem.target_account_ids) ? prefillItem.target_account_ids : []);
          const match = (this.autopub.studioVideos || []).find(v => v.fileName === prefillItem.rel_video);
          if (match) {
            await this.apSelectStudioVideo(explicitIds.length ? { ...match, targetAccountIds: explicitIds } : match);
          } else {
            await this.apSelectStudioVideo({
              fileName: prefillItem.rel_video,
              fileSize: prefillItem.fileSize || 0,
              videoUrl: `/output-final/${prefillItem.rel_video}`,
              thumbnailUrl: prefillItem.rel_thumbnail ? `/output-final/${prefillItem.rel_thumbnail}` : null,
              caption: prefillItem.caption || '',
              vault: prefillItem.vault || (String(prefillItem.rel_video || '').startsWith('reup/') ? 'reup' : 'threads'),
              profileSlug: prefillItem.profileSlug || prefillItem.profile_slug || 'default',
              profileName: prefillItem.profileName || prefillItem.profile_name || '',
              creatorName: prefillItem.creatorName || prefillItem.creator_name || '',
              targetAccountIds: explicitIds
            });
          }
        }
      },

      sendOutputToAutopub(item) {
        this.openAutopub('create', item);
      },

      async checkAutopubHealth(force = false) {
        const now = Date.now();
        if (!force && this.autopub.online && this.autopub.dbReady && (now - (this.autopub._healthCheckedAt || 0)) < 60000) {
          return;
        }
        try {
          if (this.autopub.standalone) {
            const base = String(this.autopub.apiUrl || '').replace(/\/+$/, '');
            const r = await fetch(`${base}/health`);
            const d = await r.json().catch(() => ({}));
            this.autopub.online = r.ok;
            this.autopub.dbReady = Boolean(d.db_ready !== undefined ? d.db_ready : r.ok);
            this.autopub.healthError = d.db_error || d.error || '';
            this.autopub._healthCheckedAt = Date.now();
            return;
          }
          const r = await fetch('/api/autopub/health');
          const d = await r.json();
          this.autopub.online = Boolean(d.online);
          this.autopub.dbReady = Boolean(d.db_ready);
          this.autopub.healthError = d.error || '';
          if (d.api_url) this.autopub.apiUrl = d.api_url;
          this.autopub._healthCheckedAt = Date.now();
        } catch (e) {
          this.autopub.online = false;
          this.autopub.dbReady = false;
          this.autopub.healthError = e && e.message ? e.message : 'Network error';
          this.autopub._healthCheckedAt = 0;
        }
      },

      async loadAutopubAll() {
        await this.checkAutopubHealth(true);
        await this.loadAutopubSubtab(this.autopub.subtab || 'overview', true);
      },

      async switchAutopubSubtab(subtab) {
        this.autopub.subtab = subtab;
        await this.loadAutopubSubtab(subtab, false);
      },

      async loadAutopubSubtab(subtab, forceMeta = false) {
        this.autopub.loading = true;
        try {
          await Promise.all([
            this.checkAutopubHealth(forceMeta),
            this.apLoadLocalDrivePrefs(forceMeta)
          ]);
          if (!this.autopub.online || !this.autopub.dbReady) return;
          if (this.autopub.standalone && !this.autopub.token) {
            this.autopub.authMode = 'login';
            this.autopub.authError = '';
            this.autopub.authModalOpen = true;
            return;
          }
          const jobs = [this.apLoadGdriveStatus(forceMeta)];
          if (subtab === 'overview') {
            jobs.push(this.loadAutopubOverview(), this.loadAutopubAccounts());
          } else if (subtab === 'accounts') {
            jobs.push(this.loadAutopubAccounts());
          } else if (subtab === 'create') {
            const hasStudio = !this.autopub.standalone || Boolean(window.__studioHasBackend && window.__studioHasBackend());
            jobs.push(
              this.loadAutopubAccounts(),
              hasStudio ? this.loadAutopubStudioVideos(true) : this.loadAutopubMedia()
            );
          } else if (subtab === 'content') {
            jobs.push(this.loadAutopubContents());
          } else if (subtab === 'media') {
            jobs.push(this.loadAutopubMedia(), this.loadAutopubStudioVideos(false));
          } else if (subtab === 'calendar') {
            jobs.push(this.loadAutopubCalendar());
          } else if (subtab === 'queue') {
            jobs.push(this.loadAutopubQueue());
          } else if (subtab === 'history') {
            jobs.push(this.loadAutopubHistory());
          } else if (subtab === 'settings') {
            jobs.push(this.loadAutopubSettings());
          }
          await Promise.all(jobs);
        } catch (e) {
          this.notify('Lỗi tải dữ liệu AutoPub: ' + e.message, 'error');
        } finally {
          this.autopub.loading = false;
        }
      },

      // --- Overview ---
      async loadAutopubOverview() {
        const [ov, act, upc] = await Promise.all([
          this.apFetch('/dashboard/overview'),
          this.apFetch('/dashboard/recent-activity?limit=6'),
          this.apFetch('/dashboard/upcoming-queue?limit=5')
        ]);
        if (ov) this.autopub.overview = ov;
        this.autopub.recentActivity = Array.isArray(act) ? act : [];
        this.autopub.upcomingQueue = Array.isArray(upc) ? upc : [];
      },

      // --- Auth ---
      openAutopubAuthModal(mode = 'login') {
        this.autopub.authMode = mode;
        this.autopub.authError = '';
        this.autopub.authModalOpen = true;
      },

      async submitAutopubAuth() {
        const f = this.autopub.authForm;
        this.autopub.authError = '';
        this.autopub.authLoading = true;
        try {
          const endpoint = this.autopub.authMode === 'register' ? '/auth/register' : '/auth/login';
          const payload = this.autopub.authMode === 'register'
            ? { email: f.email.trim(), password: f.password, name: f.name.trim() || undefined }
            : { email: f.email.trim(), password: f.password };
          const res = await this.apFetch(endpoint, { method: 'POST', body: JSON.stringify(payload) });
          if (res && res.accessToken) {
            localStorage.setItem('autopub_token', res.accessToken);
            localStorage.setItem('autopub_user', JSON.stringify(res.user || { email: f.email }));
            this.autopub.token = res.accessToken;
            this.autopub.user = res.user || { email: f.email };
            this.autopub.authModalOpen = false;
            await this.apSaveLocalDrivePrefs();
            if (typeof this.syncSupabaseSessionFromAutopub === 'function') {
              await this.syncSupabaseSessionFromAutopub(res.accessToken, res.user || { email: f.email });
            }
            this.notify('Đăng nhập AutoPub Workspace thành công!', 'success');
            await this.loadAutopubAll();
            await this.apSyncDriveWorkspaceConfig(true);
          }
        } catch (e) {
          this.autopub.authError = e.message || 'Xác thực thất bại';
        } finally {
          this.autopub.authLoading = false;
        }
      },

      switchAutopubDemoMode() {
        localStorage.removeItem('autopub_token');
        localStorage.removeItem('autopub_user');
        this.autopub.token = '';
        this.autopub.user = null;
        if (typeof fetch !== 'undefined' && !this.isStudioStandalone) {
          fetch('/api/supabase/logout-account', { method: 'POST' }).catch(() => {});
        }
        if (this.autopub.standalone) {
          this.autopub.accounts = [];
          this.autopub.contents = [];
          this.autopub.mediaItems = [];
          this.autopub.queueTasks = [];
          this.autopub.calendarTasks = [];
          this.autopub.historyTasks = [];
          this.autopub.recentActivity = [];
          this.autopub.upcomingQueue = [];
          this.autopub.gdriveStatus = Object.assign({}, this.autopub.gdriveStatus, { connected: false, email: null });
          this.autopub.authMode = 'login';
          this.autopub.authError = '';
          this.autopub.authModalOpen = true;
          this.notify('Đã đăng xuất khỏi AutoPub Workspace.', 'success');
          return;
        }
        this.autopub.authModalOpen = false;
        this.apSaveLocalDrivePrefs();
        this.notify('Đang sử dụng Demo Workspace (không cần đăng nhập).', 'success');
        this.loadAutopubAll();
      },

      // --- Google Drive Inventory ---
      async apSyncDriveWorkspaceConfig(triggerStudioSync = false) {
        try {
          const cfg = await this.apFetch('/settings/drive-sync');
          if (cfg && typeof this.triggerUnifiedDriveSync === 'function') {
            const hasStudio = !this.autopub.standalone || Boolean(window.__studioHasBackend && window.__studioHasBackend());
            if (hasStudio && triggerStudioSync) {
              await this.triggerUnifiedDriveSync({
                trigger: 'autopub_login',
                meme_folder_id: cfg.memeFolderId || '',
                bg_folder_id: cfg.bgFolderId || '',
              });
            }
          }
        } catch (e) {}
      },

      async apLoadGdriveStatus(force = false) {
        const now = Date.now();
        if (!force && (now - (this.autopub._gdriveCheckedAt || 0)) < 60000) {
          return;
        }
        try {
          const st = await this.apFetch('/media/gdrive/status');
          if (st) {
            this.autopub.gdriveStatus = Object.assign({}, this.autopub.gdriveStatus, st);
            this.autopub._gdriveCheckedAt = Date.now();
          }
        } catch (e) {
          this.autopub.gdriveStatus.connected = false;
          this.autopub._gdriveCheckedAt = 0;
        }
      },

      async apConnectGdrive() {
        this.autopub.gdriveStatus.loading = true;
        try {
          const data = await this.apFetch('/media/gdrive/connect');
          if (data?.url) {
            window.location.href = data.url;
          } else {
            this.notify('Không lấy được link OAuth Google Drive.', 'error');
          }
        } catch (e) {
          this.notify('Lỗi kết nối Google Drive: ' + e.message, 'error');
        } finally {
          this.autopub.gdriveStatus.loading = false;
        }
      },

      async apDisconnectGdrive() {
        if (!window.confirm('Ngắt kết nối Google Drive khỏi AutoPub?')) return;
        try {
          await this.apFetch('/media/gdrive/disconnect', { method: 'DELETE' });
          this.autopub.gdriveStatus.connected = false;
          this.autopub.gdriveStatus.email = null;
          this.notify('Đã ngắt kết nối Google Drive.', 'success');
        } catch (e) {
          this.notify('Lỗi ngắt kết nối Google Drive: ' + e.message, 'error');
        }
      },

      apMarkDrivePrefsDirty() {
        this.autopub.drivePrefsDirty = true;
      },

      async apLoadLocalDrivePrefs(force = false) {
        if (this.autopub.standalone) return;
        if (!force && this.autopub._localPrefsLoaded) return;
        try {
          const r = await fetch('/api/autopub/local-drive-prefs');
          const d = await r.json();
          this.autopub.autoUploadDrive = Boolean(d.auto_upload);
          this.autopub.deleteLocalAfterDrive = Boolean(d.delete_local);
          this.autopub.driveRetentionMode = d.retention_mode || (d.delete_local ? 'immediate' : 'keep_all');
          this.autopub.driveRetentionDays = Number(d.drive_retention_days || 15);
          this.autopub.driveRetentionScope = d.drive_retention_scope || 'pending_only';
          this.autopub.drivePrefsDirty = false;
          this.autopub._localPrefsLoaded = true;
          if (this.autopub.token && !d.has_token) {
            await this.apSaveLocalDrivePrefs({ notifyUser: false });
          }
        } catch (e) { }
      },

      async apSaveLocalDrivePrefs(opts = {}) {
        if (this.autopub.standalone) return;
        const notifyUser = Boolean(opts && opts.notifyUser);
        const applyCleanup = Boolean(opts && opts.applyCleanup);
        this.autopub.drivePrefsSaving = true;
        try {
          localStorage.setItem('autopub_auto_upload_set', '1');
          const res = await fetch('/api/autopub/local-drive-prefs', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              auto_upload: Boolean(this.autopub.autoUploadDrive),
              delete_local: Boolean(this.autopub.deleteLocalAfterDrive || this.autopub.driveRetentionMode === 'immediate'),
              retention_mode: this.autopub.driveRetentionMode || 'keep_all',
              drive_retention_days: Math.max(1, Math.min(365, Number(this.autopub.driveRetentionDays || 15))),
              drive_retention_scope: this.autopub.driveRetentionScope || 'pending_only',
              token: this.autopub.token || ''
            })
          });
          const data = await res.json().catch(() => ({}));
          if (!res.ok || data.success === false) {
            throw new Error(data.error || ('HTTP ' + res.status));
          }
          this.autopub.autoUploadDrive = Boolean(data.auto_upload);
          this.autopub.deleteLocalAfterDrive = Boolean(data.delete_local);
          this.autopub.driveRetentionMode = data.retention_mode || this.autopub.driveRetentionMode || 'keep_all';
          if (data.drive_retention_days) this.autopub.driveRetentionDays = Number(data.drive_retention_days);
          if (data.drive_retention_scope) this.autopub.driveRetentionScope = data.drive_retention_scope;
          this.autopub.drivePrefsDirty = false;
          this.autopub.drivePrefsSavedAt = new Date().toLocaleTimeString('vi-VN', { hour12: false });

          let freedNote = '';
          if (applyCleanup) {
            try {
              const cRes = await fetch('/api/storage/cleanup', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ retention_mode: this.autopub.driveRetentionMode })
              });
              const cData = await cRes.json().catch(() => ({}));
              if (cData && cData.stats && typeof this.storageStats !== 'undefined') {
                this.storageStats = cData.stats;
              }
              const freed = (cData?.mp4_cleanup?.freed_mb || 0) + (cData?.temp_cleanup?.freed_mb || 0);
              if (freed > 0) {
                freedNote = ` • Đã dọn ${freed.toFixed(1)} MB`;
              }
            } catch (e) {}
          }

          if (notifyUser && typeof this.notify === 'function') {
            const modeLabels = {
              keep_latest_5: 'Giữ 5 video mới nhất',
              immediate: 'Xóa MP4 ngay sau khi lên Drive',
              keep_24h: 'Giữ 24 giờ rồi xóa',
              keep_all: 'Giữ toàn bộ ở máy'
            };
            const ml = modeLabels[this.autopub.driveRetentionMode] || this.autopub.driveRetentionMode;
            this.notify(
              `✅ Đã lưu cài đặt Drive: Tự động đẩy = ${this.autopub.autoUploadDrive ? 'BẬT' : 'TẮT'} | Lưu máy: ${ml}${freedNote}`,
              'success'
            );
          }
        } catch (e) {
          if (notifyUser && typeof this.notify === 'function') {
            this.notify('❌ Lưu cài đặt Drive thất bại: ' + (e.message || e), 'error');
          }
        } finally {
          this.autopub.drivePrefsSaving = false;
        }
      },

      async apPushPendingVideosToDrive() {
        if (this.autopub.standalone || this.autopub.pushingPendingDrive) return;
        this.autopub.pushingPendingDrive = true;
        try {
          if (this.autopub.drivePrefsDirty) {
            await this.apSaveLocalDrivePrefs({ notifyUser: false });
          }
          const res = await fetch('/api/vault/videos/bulk_upload_drive', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              vault: 'all',
              profile_slug: 'all',
              delete_local: Boolean(this.autopub.deleteLocalAfterDrive || this.autopub.driveRetentionMode === 'immediate'),
              token: this.autopub.token || ''
            })
          });
          const data = await res.json().catch(() => ({}));
          if (!res.ok && res.status !== 409) {
            throw new Error(data.error || ('HTTP ' + res.status));
          }
          if (res.status === 409) {
            this.notify('⚠️ Tiến trình đẩy Google Drive hàng loạt đang chạy nền rồi.', 'warning');
          } else if (data.started) {
            this.notify(`🚀 Đang đẩy nền ${data.total || 0} video chưa lên Google Drive!`, 'success');
            if (typeof this.startBulkDrivePolling === 'function') {
              this.startBulkDrivePolling();
            }
          } else {
            this.notify(data.message || 'ℹ️ Toàn bộ video trên PC đã có trên Google Drive.', 'info');
          }
        } catch (e) {
          this.notify('❌ Lỗi kích hoạt đẩy Drive: ' + (e.message || e), 'error');
        } finally {
          this.autopub.pushingPendingDrive = false;
        }
      },

      // --- Accounts & Proxy Pool ---
      async loadAutopubAccounts() {
        const list = await this.apFetch('/social-accounts');
        this.autopub.accounts = Array.isArray(list) ? list : (list?.accounts || list?.data || []);
        this.loadAutopubProxies().catch(() => {});
      },

      async loadAutopubProxies() {
        this.autopub.proxiesLoading = true;
        try {
          const list = await this.apFetch('/proxies');
          this.autopub.proxies = Array.isArray(list) ? list : (list?.data || []);
        } catch (e) {
          this.autopub.proxies = this.autopub.proxies || [];
        } finally {
          this.autopub.proxiesLoading = false;
        }
      },

      async apAddProxy() {
        const pf = this.autopub.proxyForm;
        const raw = String(pf.raw || '').trim();
        if (!raw) {
          this.notify('Vui lòng nhập chuỗi Proxy (vd: user:pass:ip:port hoặc http://user:pass@ip:port).', 'error');
          return;
        }
        pf.busy = true;
        try {
          const res = await this.apFetch('/proxies', {
            method: 'POST',
            body: JSON.stringify({
              raw,
              label: String(pf.label || '').trim() || undefined,
              protocol: pf.protocol || 'http',
              ispType: pf.ispType || 'residential_isp',
              maxAccountsPerPlatform: Number(pf.maxAccountsPerPlatform || 2),
              autoTest: true
            })
          });
          pf.raw = '';
          pf.label = '';
          await this.loadAutopubProxies();
          const tr = res && res.testResult;
          if (tr && tr.ok) {
            this.notify(`✅ Đã thêm Proxy ${res.label} (${tr.country || '?'} · ${tr.resolvedIp} · ${tr.latencyMs}ms)!`, 'success');
          } else if (tr && !tr.ok) {
            this.notify(`⚠️ Đã lưu Proxy nhưng Test IP lỗi: ${tr.error || 'Không kết nối được'}`, 'error');
          } else {
            this.notify('✅ Đã thêm Proxy mới!', 'success');
          }
        } catch (e) {
          this.notify('Lỗi thêm Proxy: ' + e.message, 'error');
        } finally {
          pf.busy = false;
        }
      },

      async apBulkImportProxies() {
        const pf = this.autopub.proxyForm;
        const lines = String(pf.bulkText || '')
          .split(/\r?\n/)
          .map(s => s.trim())
          .filter(Boolean);
        if (!lines.length) {
          this.notify('Hãy dán ít nhất 1 dòng proxy.', 'error');
          return;
        }
        pf.busy = true;
        try {
          const res = await this.apFetch('/proxies/bulk-import', {
            method: 'POST',
            body: JSON.stringify({
              lines,
              defaultProtocol: pf.protocol || 'http',
              ispType: pf.ispType || 'residential_isp',
              maxAccountsPerPlatform: Number(pf.maxAccountsPerPlatform || 2),
              labelPrefix: String(pf.label || '').trim() || 'VN-ISP'
            })
          });
          pf.bulkText = '';
          pf.bulkOpen = false;
          await this.loadAutopubProxies();
          this.notify(
            `📥 Nhập xong: ${res.createdCount || 0} thêm mới, ${res.skippedCount || 0} trùng, ${res.errorCount || 0} lỗi.`,
            (res.createdCount || 0) > 0 ? 'success' : 'error'
          );
        } catch (e) {
          this.notify('Lỗi nhập hàng loạt Proxy: ' + e.message, 'error');
        } finally {
          pf.busy = false;
        }
      },

      async apTestProxy(proxyId) {
        this.autopub.testingProxyId = proxyId;
        try {
          const res = await this.apFetch(`/proxies/${encodeURIComponent(proxyId)}/test`, { method: 'POST' });
          await this.loadAutopubProxies();
          const tr = res && res.testResult;
          if (tr && tr.ok) {
            this.notify(`🛡️ ${res.label}: IP ${tr.resolvedIp} (${tr.country || '?'}${tr.ispName ? ' · ' + tr.ispName : ''}) · ${tr.latencyMs}ms`, 'success');
          } else {
            this.notify(`❌ Proxy lỗi: ${(tr && tr.error) || 'Không kết nối được'}`, 'error');
          }
        } catch (e) {
          this.notify('Lỗi Test Proxy: ' + e.message, 'error');
        } finally {
          this.autopub.testingProxyId = '';
        }
      },

      async apToggleProxyActive(proxy) {
        if (!proxy || !proxy.id) return;
        try {
          await this.apFetch(`/proxies/${encodeURIComponent(proxy.id)}`, {
            method: 'PATCH',
            body: JSON.stringify({ isActive: !proxy.isActive })
          });
          await Promise.all([this.loadAutopubProxies(), this.loadAutopubAccounts()]);
          this.notify(proxy.isActive ? `⏸️ Đã tạm tắt Proxy ${proxy.label}` : `▶️ Đã bật Proxy ${proxy.label}`, 'info');
        } catch (e) {
          this.notify('Lỗi cập nhật Proxy: ' + e.message, 'error');
        }
      },

      async apDeleteProxy(proxyId, label = '') {
        if (!window.confirm(`Xóa Proxy ${label || proxyId}? Các tài khoản đang gắn sẽ chuyển về Direct.`)) return;
        try {
          await this.apFetch(`/proxies/${encodeURIComponent(proxyId)}`, { method: 'DELETE' });
          await Promise.all([this.loadAutopubProxies(), this.loadAutopubAccounts()]);
          this.notify(`Đã xóa Proxy ${label || ''}.`, 'success');
        } catch (e) {
          this.notify('Lỗi xóa Proxy: ' + e.message, 'error');
        }
      },

      async apAssignAccountProxy(acc, proxyId, forceOverride = false) {
        if (!acc || !acc.id) return;
        const pid = String(proxyId || '').trim();
        this.autopub.assigningAccountId = acc.id;
        try {
          await this.apFetch(`/social-accounts/${encodeURIComponent(acc.id)}/proxy`, {
            method: 'PATCH',
            body: JSON.stringify({
              proxyId: pid || null,
              proxyMode: pid ? 'PROXY_ALL' : 'DIRECT',
              forceOverride
            })
          });
          await Promise.all([this.loadAutopubAccounts(), this.loadAutopubProxies()]);
          this.notify(pid ? `🛡️ Đã gắn Proxy cho ${this.apAccountDisplayName(acc)}!` : `🌐 Đã chuyển ${this.apAccountDisplayName(acc)} sang Direct.`, 'success');
        } catch (e) {
          const msg = String(e.message || '');
          if (!forceOverride && msg.includes('giới hạn') && window.confirm(msg + '\n\nBạn có chắc chắn muốn ghi đè giới hạn này không?')) {
            await this.apAssignAccountProxy(acc, proxyId, true);
            return;
          }
          this.notify('Không gắn được Proxy: ' + msg, 'error');
          await this.loadAutopubAccounts();
        } finally {
          this.autopub.assigningAccountId = '';
        }
      },

      async apAutoAssignProxies(platforms = ['THREADS', 'FACEBOOK', 'TIKTOK', 'YOUTUBE']) {
        this.autopub.proxyForm.busy = true;
        try {
          const res = await this.apFetch('/proxies/auto-assign', {
            method: 'POST',
            body: JSON.stringify({ platforms })
          });
          await Promise.all([this.loadAutopubAccounts(), this.loadAutopubProxies()]);
          this.notify(
            `⚡ Đã tự động gắn Proxy cho ${res.assignedCount || 0} tài khoản${res.unassignedCount ? ` (${res.unassignedCount} acc chưa có slot trống)` : ''}!`,
            (res.assignedCount || 0) > 0 ? 'success' : 'info'
          );
        } catch (e) {
          this.notify('Lỗi tự chia Proxy: ' + e.message, 'error');
        } finally {
          this.autopub.proxyForm.busy = false;
        }
      },

      async apImportStudioProxies() {
        if (this.autopub.standalone && !(window.__studioHasBackend && window.__studioHasBackend())) {
          this.notify('Cần mở Studio Backend cục bộ để lấy danh sách Proxy Studio.', 'error');
          return;
        }
        this.autopub.proxyForm.busy = true;
        try {
          const r = await fetch('/api/proxies');
          const d = await r.json();
          const lines = ((d && d.proxies) || []).filter(p => p.proxy_url).map(p => p.proxy_url);
          if (!lines.length) {
            this.notify('Kho Proxy trong tab Hệ Thống đang trống.', 'info');
            return;
          }
          const res = await this.apFetch('/proxies/bulk-import', {
            method: 'POST',
            body: JSON.stringify({ lines, labelPrefix: 'Studio-PRX', maxAccountsPerPlatform: 2 })
          });
          await this.loadAutopubProxies();
          this.notify(`📥 Đồng bộ xong ${res.createdCount || 0} Proxy từ Studio (${res.skippedCount || 0} trùng)!`, 'success');
        } catch (e) {
          this.notify('Lỗi đồng bộ Proxy Studio: ' + e.message, 'error');
        } finally {
          this.autopub.proxyForm.busy = false;
        }
      },

      apAccountProxyLabel(acc) {
        if (!acc || String(acc.proxyMode || 'DIRECT').toUpperCase() !== 'PROXY_ALL' || !acc.proxy) {
          return '🌐 Direct';
        }
        const pr = acc.proxy;
        const statusFlag = pr.isActive === false ? '⚠️ Tắt: ' : '🛡️ ';
        const geo = pr.country ? ` · ${pr.country}` : '';
        return `${statusFlag}${pr.label || pr.host}${geo}`;
      },

      async connectAutopubPlatform(platform) {
        const plat = String(platform || '').toLowerCase();
        if (plat === 'youtube') {
          await this.apStartOAuthRedirect('youtube');
          return;
        }
        this.autopub.connectModal = {
          open: true,
          platform: plat,
          token: '',
          busy: false
        };
      },

      async apStartOAuthRedirect(platform) {
        this.autopub.connectModal.busy = true;
        try {
          const data = await this.apFetch(`/social-accounts/${encodeURIComponent(platform)}/connect`);
          const url = data?.url || data?.authUrl;
          if (url) {
            this.autopub.connectModal.open = false;
            window.location.href = url;
          } else {
            this.notify(`Không lấy được link OAuth cho ${platform}.`, 'error');
          }
        } catch (e) {
          this.autopub.oauthBanner = {
            type: 'error',
            title: `Không khởi tạo được OAuth ${platform.toUpperCase()}`,
            message: e.message
          };
          this.notify(e.message, 'error');
        } finally {
          this.autopub.connectModal.busy = false;
        }
      },

      async apSubmitManualToken() {
        const plat = this.autopub.connectModal.platform;
        const tok = (this.autopub.connectModal.token || '').trim();
        if (!tok) {
          this.notify('Vui lòng dán Access Token.', 'error');
          return;
        }
        this.autopub.connectModal.busy = true;
        try {
          await this.apFetch(`/social-accounts/${encodeURIComponent(plat)}/manual-token`, {
            method: 'POST',
            body: JSON.stringify({ token: tok })
          });
          this.autopub.connectModal.open = false;
          this.autopub.oauthBanner = {
            type: 'success',
            title: 'Thành công',
            message: `🎉 Kết nối tài khoản ${plat.toUpperCase()} bằng Token thành công!`
          };
          this.notify(`Kết nối ${plat.toUpperCase()} thành công!`, 'success');
          await this.loadAutopubAccounts();
        } catch (e) {
          this.autopub.oauthBanner = {
            type: 'error',
            title: 'Lỗi kết nối',
            message: e.message
          };
          this.notify(`Lỗi kết nối ${plat}: ${e.message}`, 'error');
        } finally {
          this.autopub.connectModal.busy = false;
        }
      },

      async refreshAutopubAccount(id) {
        this.autopub.refreshingAccountId = id;
        try {
          await this.apFetch(`/social-accounts/${encodeURIComponent(id)}/refresh`, { method: 'POST' });
          this.notify('Đã làm mới OAuth token.', 'success');
          await this.loadAutopubAccounts();
        } catch (e) {
          this.notify('Làm mới token thất bại: ' + e.message, 'error');
        } finally {
          this.autopub.refreshingAccountId = '';
        }
      },

      async disconnectAutopubAccount(id, name = '') {
        if (!window.confirm(`Ngắt kết nối tài khoản ${name || id}?`)) return;
        try {
          await this.apFetch(`/social-accounts/${encodeURIComponent(id)}`, { method: 'DELETE' });
          this.notify('Đã ngắt kết nối tài khoản.', 'success');
          await this.loadAutopubAccounts();
        } catch (e) {
          this.notify('Không ngắt được tài khoản: ' + e.message, 'error');
        }
      },

      // --- Studio Videos & Create Post ---
      async loadAutopubStudioVideos(autoLoadFirst = false) {
        const hasStudio = !this.autopub.standalone || Boolean(window.__studioHasBackend && window.__studioHasBackend());
        if (!hasStudio) {
          this.autopub.studioVideos = [];
          return;
        }
        this.autopub.studioLoading = true;
        try {
          const headers = { 'x-user-id': DEMO_USER_ID };
          if (this.autopub.token) headers['Authorization'] = `Bearer ${this.autopub.token}`;
          const res = await fetch('/api/autopub/local-studio-videos', { headers });
          const list = res.ok ? await res.json() : await this.apFetch('/media/studio-videos');
          this.autopub.studioVideos = Array.isArray(list) ? list : [];
          const cf = this.autopub.createForm;
          if (
            autoLoadFirst &&
            !this.autopub.hasAutoLoadedStudio &&
            this.autopub.studioVideos.length > 0 &&
            !(cf.uploadedMedia || []).length &&
            !cf.title &&
            !cf.caption
          ) {
            this.autopub.hasAutoLoadedStudio = true;
            const firstUnpub = this.autopub.studioVideos.find(v => !v.isPublished) || this.autopub.studioVideos[0];
            if (firstUnpub) {
              await this.apSelectStudioVideo(firstUnpub);
            }
          }
        } catch (e) {
          this.autopub.studioVideos = [];
        } finally {
          this.autopub.studioLoading = false;
        }
      },

      apAccountDisplayName(acc) {
        if (!acc || typeof acc !== 'object') return '';
        return String(acc.accountName || acc.displayName || acc.name || acc.username || acc.platformAccountId || acc.id || '').trim();
      },

      apFilteredAccountsByPlatform(filterVal = 'ALL') {
        const list = this.autopub?.accounts || [];
        const f = String(filterVal || 'ALL').trim().toUpperCase();
        if (!f || f === 'ALL') return list;
        return list.filter(a => String(a.platform || '').toUpperCase() === f);
      },

      apAccountCountByPlatform(plat = 'ALL') {
        return this.apFilteredAccountsByPlatform(plat).length;
      },

      apToggleAllPlatforms() {
        const allPlats = ['FACEBOOK', 'THREADS', 'TIKTOK', 'YOUTUBE'];
        const cur = this.autopub.createForm.selectedPlatforms || [];
        const hasAll = allPlats.every(p => cur.includes(p));
        this.autopub.createForm.selectedPlatforms = hasAll ? [] : allPlats.slice();
        const validIds = new Set(this.apAvailableTargetAccounts.map(a => a.id));
        this.autopub.createForm.selectedAccountIds = this.autopub.createForm.selectedAccountIds.filter(id => validIds.has(id));
        if (this.autopub.createForm.selectedPlatforms.length && !this.autopub.createForm.selectedPlatforms.includes(this.autopub.createForm.previewTab)) {
          this.autopub.createForm.previewTab = this.autopub.createForm.selectedPlatforms[0];
        }
      },

      apSelectAllAvailableAccounts() {
        this.autopub.createForm.selectedAccountIds = this.apAvailableTargetAccounts.map(a => a.id);
      },

      apClearSelectedAccounts() {
        this.autopub.createForm.selectedAccountIds = [];
      },

      apTogglePlatform(plat) {
        const list = this.autopub.createForm.selectedPlatforms;
        const idx = list.indexOf(plat);
        if (idx >= 0) list.splice(idx, 1);
        else list.push(plat);
        const validIds = new Set(this.apAvailableTargetAccounts.map(a => a.id));
        this.autopub.createForm.selectedAccountIds = this.autopub.createForm.selectedAccountIds.filter(id => validIds.has(id));
        if (list.length && !list.includes(this.autopub.createForm.previewTab)) {
          this.autopub.createForm.previewTab = list[0];
        }
      },

      apToggleTargetAccount(accId) {
        const ids = this.autopub.createForm.selectedAccountIds;
        const idx = ids.indexOf(accId);
        if (idx >= 0) ids.splice(idx, 1);
        else ids.push(accId);
      },

      apPreviewAccountFor(platform) {
        const accounts = (this.autopub.accounts || []).filter(a => a.platform === platform);
        const sel = this.autopub.createForm.selectedAccountIds || [];
        if (sel.length) {
          const hit = accounts.find(a => sel.includes(a.id));
          if (hit) return hit;
        }
        return accounts[0] || null;
      },

      apParseStudioCaption(raw, fallbackName = '') {
        const text = String(raw || '').trim();
        let title = '';
        let caption = '';
        let hashtags = '';
        if (text) {
          const tm = text.match(/🎬\s*TIÊU ĐỀ:\s*([^\r\n]+)/i);
          if (tm) title = tm[1].trim();
          const cm = text.match(/📝\s*CAPTION[^\r\n:]*:\s*([\s\S]*?)(?=🏷️\s*HASHTAGS:|$)/i);
          caption = cm ? cm[1].trim() : text;
          const hm = text.match(/🏷️\s*HASHTAGS:\s*([\s\S]*)/i);
          if (hm) hashtags = hm[1].replace(/[\r\n]+/g, ' ').trim();
        }
        if (!title && fallbackName) {
          title = fallbackName.replace(/\/video\.mp4$/i, '').replace(/\.mp4$/i, '').replace(/_/g, ' ');
        }
        return {
          title: title.slice(0, 100),
          caption,
          hashtags
        };
      },

      async _apUploadStudioVideoToCloud(item) {
        const useDrive = Boolean(this.autopub.gdriveStatus?.connected);
        const endpoint = useDrive
          ? '/api/autopub/studio-videos/upload-drive'
          : '/api/autopub/studio-videos/upload-direct';
        const headers = { 'Content-Type': 'application/json', 'x-user-id': DEMO_USER_ID };
        if (this.autopub.token) headers['Authorization'] = `Bearer ${this.autopub.token}`;
        const res = await fetch(endpoint, {
          method: 'POST',
          headers,
          body: JSON.stringify({
            fileName: item.fileName,
            deleteLocal: useDrive ? Boolean(this.autopub.deleteLocalAfterDrive) : false
          })
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
          throw new Error(data.message || `HTTP ${res.status}`);
        }
        return data;
      },

      apFindVaultProfile(vault, profileSlug) {
        const vKey = String(vault || 'threads').toLowerCase() === 'reup' ? 'reup' : 'threads';
        const pSlug = String(profileSlug || 'default').trim() || 'default';
        const list = (this.vaultProfiles && Array.isArray(this.vaultProfiles[vKey])) ? this.vaultProfiles[vKey] : [];
        return list.find(p => p.slug === pSlug) || null;
      },

      apApplyProfileBinding(vault, profileSlug, existingHashtags = '') {
        const cf = this.autopub.createForm;
        const prof = this.apFindVaultProfile(vault, profileSlug);
        if (!prof) return null;
        const boundIds = Array.isArray(prof.account_ids) ? prof.account_ids.map(String).filter(Boolean) : [];
        if (boundIds.length) {
          const allAccs = Array.isArray(this.autopub.accounts) ? this.autopub.accounts : [];
          if (allAccs.length) {
            const matchedAccs = allAccs.filter(a => boundIds.includes(String(a.id)));
            if (matchedAccs.length) {
              cf.selectedAccountIds = matchedAccs.map(a => a.id);
              const plats = Array.from(new Set(matchedAccs.map(a => a.platform).filter(Boolean)));
              if (plats.length) {
                cf.selectedPlatforms = plats;
                if (!plats.includes(cf.previewTab)) cf.previewTab = plats[0];
              }
            } else {
              cf.selectedAccountIds = boundIds.slice();
            }
          } else {
            cf.selectedAccountIds = boundIds.slice();
          }
        }
        if (prof.default_hashtags && !String(existingHashtags || '').trim()) {
          cf.hashtags = String(prof.default_hashtags).trim();
        }
        return prof;
      },

      async apSelectStudioVideo(item) {
        const cf = this.autopub.createForm;
        const parsed = this.apParseStudioCaption(item.caption, item.fileName);
        if (parsed.title) cf.title = parsed.title;
        if (parsed.caption) {
          cf.caption = parsed.caption;
          if (cf.syncDescriptionWithCaption) cf.description = parsed.caption;
        }
        if (parsed.hashtags) cf.hashtags = parsed.hashtags;

        const explicitIds = Array.isArray(item.targetAccountIds)
          ? item.targetAccountIds.map(String).filter(Boolean)
          : (Array.isArray(item.target_account_ids) ? item.target_account_ids.map(String).filter(Boolean) : []);
        const inferredVault = item.vault || (String(item.fileName || '').startsWith('reup/') ? 'reup' : 'threads');
        const inferredSlug = item.profileSlug || item.profile_slug || 'default';
        if (explicitIds.length) {
          const allAccs = Array.isArray(this.autopub.accounts) ? this.autopub.accounts : [];
          const matchedAccs = allAccs.filter(a => explicitIds.includes(String(a.id)));
          if (matchedAccs.length) {
            cf.selectedAccountIds = matchedAccs.map(a => a.id);
            const plats = Array.from(new Set(matchedAccs.map(a => a.platform).filter(Boolean)));
            if (plats.length) {
              cf.selectedPlatforms = plats;
              if (!plats.includes(cf.previewTab)) cf.previewTab = plats[0];
            }
          } else {
            cf.selectedAccountIds = explicitIds.slice();
          }
          this.apApplyProfileBinding(inferredVault, inferredSlug, parsed.hashtags);
          if (matchedAccs.length) {
            cf.selectedAccountIds = matchedAccs.map(a => a.id);
          } else {
            cf.selectedAccountIds = explicitIds.slice();
          }
          this.notify(`Đã chọn ${cf.selectedAccountIds.length} Page gắn sẵn trên Video!`, 'info');
        } else {
          const boundProf = this.apApplyProfileBinding(inferredVault, inferredSlug, parsed.hashtags);
          if (boundProf && (boundProf.account_ids || []).length) {
            this.notify(`Đã tự động chọn kênh & hashtag theo Profile "${boundProf.name || inferredSlug}"`, 'info');
          }
        }

        cf.uploadedMedia = [{
          id: '',
          isPendingImport: true,
          originalName: item.fileName,
          mimeType: 'video/mp4',
          fileSize: item.fileSize || 0,
          url: item.videoUrl || `/output-final/${item.fileName}`,
          thumbnailUrl: item.thumbnailUrl || null
        }];
        cf.importingFileName = item.fileName;
        this.autopub.studioModalOpen = false;

        try {
          const media = await this._apUploadStudioVideoToCloud(item);
          cf.uploadedMedia = [{
            ...media,
            thumbnailUrl: item.thumbnailUrl || null,
            isPendingImport: false
          }];
          const targetLabel = this.autopub.gdriveStatus?.connected ? 'Google Drive' : 'AutoPub Server';
          this.notify(`Đã đẩy & đồng bộ video ${item.fileName} lên ${targetLabel}!`, 'success');
          await this.loadAutopubStudioVideos(false);
        } catch (e) {
          cf.uploadedMedia = [];
          this.notify('Lỗi chuẩn bị video: ' + e.message, 'error');
        } finally {
          cf.importingFileName = '';
        }
      },

      async apImportStudioVideoToLibrary(item) {
        this.autopub.createForm.importingFileName = item.fileName;
        try {
          await this._apUploadStudioVideoToCloud(item);
          const targetLabel = this.autopub.gdriveStatus?.connected ? 'Google Drive' : 'Thư viện Media';
          this.notify(`Đã đẩy ${item.fileName} lên ${targetLabel}!`, 'success');
          await Promise.all([
            this.loadAutopubMedia(),
            this.loadAutopubStudioVideos(false)
          ]);
        } catch (e) {
          this.notify('Lỗi đẩy video: ' + e.message, 'error');
        } finally {
          this.autopub.createForm.importingFileName = '';
        }
      },

      async apToggleStudioPublished(item) {
        try {
          const res = await fetch('/api/autopub/studio-videos/toggle-published', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ fileName: item.fileName, isPublished: !item.isPublished })
          });
          if (!res.ok) throw new Error(`HTTP ${res.status}`);
          await this.loadAutopubStudioVideos(false);
        } catch (e) {
          this.notify('Không đổi được trạng thái: ' + e.message, 'error');
        }
      },

      async apScheduleDripBatch(items, opts = {}) {
        const list = Array.isArray(items) ? items.filter(it => it && it.fileName) : [];
        if (!list.length) {
          this.notify('Chưa chọn video nào để lên lịch nhỏ giọt.', 'error');
          return { scheduled: 0, failed: 0 };
        }
        const vault = String(opts.vault || list[0].vault || 'reup').toLowerCase();
        const profileSlug = String(opts.profileSlug || list[0].profileSlug || 'default');
        const profile = opts.profile || this.apFindVaultProfile(vault, profileSlug);

        let rawTimes = Array.isArray(opts.postTimes) ? opts.postTimes : String(opts.timesText || (profile?.post_times || ['09:00', '18:00']).join(',')).split(/[,\s]+/);
        const cleanTimes = rawTimes
          .map(t => String(t || '').trim())
          .filter(t => /^\d{1,2}:\d{2}$/.test(t))
          .map(t => {
            const [hh, mm] = t.split(':').map(Number);
            return `${String(Math.min(23, Math.max(0, hh))).padStart(2, '0')}:${String(Math.min(59, Math.max(0, mm))).padStart(2, '0')}`;
          })
          .sort();
        const times = cleanTimes.length ? cleanTimes : ['09:00', '18:00'];

        const minTs = Date.now() + 5 * 60 * 1000;
        let baseDay = opts.startDate ? new Date(`${opts.startDate}T00:00:00`) : new Date();
        if (Number.isNaN(baseDay.getTime())) baseDay = new Date();
        baseDay.setHours(0, 0, 0, 0);

        const slots = [];
        let dayOffset = 0;
        while (slots.length < list.length && dayOffset < 365) {
          const day = new Date(baseDay.getTime() + dayOffset * 86400000);
          for (const tm of times) {
            if (slots.length >= list.length) break;
            const [hh, mm] = tm.split(':').map(Number);
            const candidate = new Date(day.getTime());
            candidate.setHours(hh, mm, 0, 0);
            if (candidate.getTime() > minTs) {
              slots.push(candidate);
            }
          }
          dayOffset += 1;
        }

        let accountIds = Array.isArray(profile?.account_ids) ? profile.account_ids.map(String).filter(Boolean) : [];
        let platforms = [];
        const allAccs = Array.isArray(this.autopub.accounts) ? this.autopub.accounts : [];
        if (accountIds.length && allAccs.length) {
          const matched = allAccs.filter(a => accountIds.includes(String(a.id)));
          if (matched.length) {
            accountIds = matched.map(a => a.id);
            platforms = Array.from(new Set(matched.map(a => a.platform).filter(Boolean)));
          }
        }
        if (!platforms.length) {
          platforms = (this.autopub.createForm?.selectedPlatforms || ['FACEBOOK', 'YOUTUBE']).slice();
        }
        if (!accountIds.length && (this.autopub.createForm?.selectedAccountIds || []).length) {
          accountIds = this.autopub.createForm.selectedAccountIds.slice();
        }

        this.autopub.dripForm.busy = true;
        let scheduled = 0;
        let failed = 0;
        try {
          for (let i = 0; i < list.length; i++) {
            const it = list[i];
            const slot = slots[i] || new Date(Date.now() + (i + 1) * 3600000);
            this.autopub.dripForm.progressText = `Đang đẩy & hẹn lịch ${i + 1}/${list.length}: ${it.fileName}`;
            try {
              const media = await this._apUploadStudioVideoToCloud(it);
              if (!media || !media.id) throw new Error('Không nhận được media.id');
              const parsed = this.apParseStudioCaption(it.caption, it.fileName);
              const hashtags = parsed.hashtags || profile?.default_hashtags || this.autopub.createForm?.hashtags || '#video #shorts';
              const payload = {
                title: parsed.title || it.title || it.fileName,
                caption: parsed.caption || parsed.title || it.fileName,
                description: parsed.caption || parsed.title || it.fileName,
                hashtags,
                targetPlatforms: platforms,
                targetAccountIds: accountIds.length ? accountIds : undefined,
                mediaIds: [media.id],
                scheduledAt: slot.toISOString(),
                publishImmediately: false
              };
              await this.apFetch('/contents', { method: 'POST', body: JSON.stringify(payload) });
              scheduled += 1;
            } catch (err) {
              console.warn('Drip schedule item error:', it.fileName, err);
              failed += 1;
            }
          }
          this.notify(
            `📅 Auto-Drip hoàn tất: ${scheduled} video đã lên lịch${failed ? ` (${failed} lỗi)` : ''}!`,
            failed && !scheduled ? 'error' : 'success'
          );
          await Promise.all([
            this.loadAutopubStudioVideos(false),
            this.loadAutopubSubtab('queue')
          ]);
        } finally {
          this.autopub.dripForm.busy = false;
          this.autopub.dripForm.progressText = '';
          this.autopub.dripForm.open = false;
        }
        return { scheduled, failed };
      },

      async apUploadCreateMedia(event) {
        const file = event?.target?.files?.[0];
        if (!file) return;
        this.autopub.createForm.uploading = true;
        try {
          const fd = new FormData();
          fd.append('file', file);
          const media = await this.apFetch('/media/upload', { method: 'POST', body: fd });
          if (media && media.url) media.url = this.apResolveMediaUrl(media.url);
          this.autopub.createForm.uploadedMedia.push(media);
          this.notify(`Đã tải lên ${file.name}!`, 'success');
        } catch (e) {
          this.notify('Upload thất bại: ' + e.message, 'error');
        } finally {
          this.autopub.createForm.uploading = false;
          if (event?.target) event.target.value = '';
        }
      },

      async apSubmitPost(action) {
        const cf = this.autopub.createForm;
        if (cf.importingFileName || (cf.uploadedMedia || []).some(m => m.isPendingImport)) {
          this.notify('Video đang được chuẩn bị và đồng bộ. Vui lòng đợi vài giây.', 'error');
          return;
        }
        const validMedia = this.apValidCreateMedia;
        const pickedIds = Array.isArray(cf.selectedAccountIds) ? cf.selectedAccountIds : [];
        let targetPlatforms = (cf.selectedPlatforms || []).slice();
        if (pickedIds.length) {
          const matchedPlats = Array.from(new Set(
            (this.autopub.accounts || [])
              .filter(a => pickedIds.includes(a.id) && a.platform)
              .map(a => String(a.platform).toUpperCase())
          ));
          if (matchedPlats.length) targetPlatforms = matchedPlats;
        }
        if (!targetPlatforms.length) {
          this.notify('Vui lòng chọn ít nhất 1 nền tảng hoặc Page muốn đăng.', 'error');
          return;
        }
        const textOnlyAllowed = targetPlatforms.every(p => ['THREADS', 'FACEBOOK'].includes(String(p).toUpperCase()));
        const hasTextContent = Boolean(String(cf.caption || cf.title || '').trim());
        if (!validMedia.length) {
          if (!textOnlyAllowed) {
            this.notify('Vui lòng chọn hoặc tải lên ít nhất 1 video/ảnh (YouTube/TikTok yêu cầu media).', 'error');
            return;
          }
          if (!hasTextContent) {
            this.notify('Vui lòng nhập nội dung bài viết hoặc chọn ít nhất 1 video/ảnh.', 'error');
            return;
          }
        }
        if (action === 'schedule') {
          if (!cf.scheduledAt) {
            this.notify('Vui lòng chọn ngày giờ hẹn đăng.', 'error');
            return;
          }
          if (new Date(cf.scheduledAt).getTime() <= Date.now()) {
            this.notify('Thời gian hẹn giờ phải nằm trong tương lai.', 'error');
            return;
          }
        }

        cf.submitting = true;
        try {
          const payload = {
            title: cf.title,
            caption: cf.caption,
            description: cf.syncDescriptionWithCaption ? cf.caption : cf.description,
            hashtags: cf.hashtags,
            targetPlatforms,
            targetAccountIds: pickedIds.length ? pickedIds : undefined,
            mediaIds: validMedia.map(m => m.id),
            scheduledAt: action === 'schedule' ? new Date(cf.scheduledAt).toISOString() : undefined,
            publishImmediately: action === 'publish'
          };
          await this.apFetch('/contents', { method: 'POST', body: JSON.stringify(payload) });
          this.notify(
            action === 'publish'
              ? '🚀 Đã gửi lệnh đăng đa kênh thành công!'
              : (action === 'schedule' ? '📅 Đã lên lịch đăng bài!' : '💾 Đã lưu bản nháp!'),
            'success'
          );
          await this.switchAutopubSubtab(action === 'schedule' ? 'queue' : 'content');
        } catch (e) {
          this.notify('Lỗi xuất bản: ' + e.message, 'error');
        } finally {
          cf.submitting = false;
        }
      },

      // --- Content Library ---
      async loadAutopubContents() {
        const st = this.autopub.contentStatusFilter;
        const q = st ? `?status=${encodeURIComponent(st)}` : '';
        const res = await this.apFetch(`/contents${q}`);
        this.autopub.contents = Array.isArray(res) ? res : (res?.data || []);
      },

      getContentPostTasks(post) {
        const raw = Array.isArray(post?.publishingTasks) ? post.publishingTasks : [];
        const list = raw
          .filter(t => t && (t.platform || t.externalPostUrl || t.status))
          .map(t => ({
            id: t.id || `${post?.id || 'p'}-${t.platform || ''}`,
            platform: String(t.platform || '').toUpperCase(),
            status: String(t.status || '').toUpperCase(),
            externalPostUrl: String(t.externalPostUrl || '').trim(),
            publishedAt: t.publishedAt || null,
            errorMessage: t.errorMessage || '',
          }));
        if (!list.length && Array.isArray(post?.targetPlatforms)) {
          return post.targetPlatforms.map(pl => ({
            id: `${post?.id || 'p'}-${pl}`,
            platform: String(pl || '').toUpperCase(),
            status: String(post?.status || '').toUpperCase(),
            externalPostUrl: '',
            publishedAt: null,
            errorMessage: '',
          }));
        }
        return list;
      },

      async apPublishContentNow(contentId) {
        this.autopub.publishingContentId = contentId;
        try {
          await this.apFetch('/publishing/publish-now', {
            method: 'POST',
            body: JSON.stringify({ contentId })
          });
          this.notify('🚀 Đã đẩy bài viết vào hàng đợi đăng ngay!', 'success');
          await this.loadAutopubContents();
        } catch (e) {
          this.notify('Lỗi đăng ngay: ' + e.message, 'error');
        } finally {
          this.autopub.publishingContentId = '';
        }
      },

      async apDeleteContent(contentId) {
        if (!window.confirm('Xóa bài viết này khỏi Kho Nội dung?')) return;
        try {
          await this.apFetch(`/contents/${encodeURIComponent(contentId)}`, { method: 'DELETE' });
          this.notify('Đã xóa bài viết.', 'success');
          await this.loadAutopubContents();
        } catch (e) {
          this.notify('Lỗi xóa bài viết: ' + e.message, 'error');
        }
      },

      // --- Media Library ---
      async loadAutopubMedia() {
        const res = await this.apFetch('/media');
        const list = Array.isArray(res) ? res : (res?.data || []);
        this.autopub.mediaItems = list.map(m => ({
          ...m,
          url: this.apResolveMediaUrl(m.url)
        }));
      },

      apSelectLibraryMedia(item) {
        if (!item || !item.id) return;
        const cf = this.autopub.createForm;
        cf.uploadedMedia = [{
          ...item,
          url: this.apResolveMediaUrl(item.url),
          isPendingImport: false
        }];
        if (!cf.title && item.originalName) {
          cf.title = String(item.originalName)
            .replace(/\.[^.]+$/, '')
            .replace(/[_-]+/g, ' ')
            .slice(0, 100);
        }
        this.autopub.mediaPickerOpen = false;
        this.notify(`Đã chọn ${item.originalName} từ Thư viện Media!`, 'success');
      },

      async apUploadLibraryMedia(event) {
        const file = event?.target?.files?.[0];
        if (!file) return;
        this.autopub.mediaUploading = true;
        try {
          const fd = new FormData();
          fd.append('file', file);
          await this.apFetch('/media/upload', { method: 'POST', body: fd });
          this.notify(`Đã tải lên ${file.name} vào MinIO!`, 'success');
          await this.loadAutopubMedia();
        } catch (e) {
          this.notify('Upload thất bại: ' + e.message, 'error');
        } finally {
          this.autopub.mediaUploading = false;
          if (event?.target) event.target.value = '';
        }
      },

      async apDeleteMedia(item) {
        if (!window.confirm(`Xóa file ${item.originalName}?`)) return;
        try {
          await this.apFetch(`/media/${encodeURIComponent(item.id)}`, { method: 'DELETE' });
          this.notify('Đã xóa media.', 'success');
          await this.loadAutopubMedia();
        } catch (e) {
          this.notify('Lỗi xóa media: ' + e.message, 'error');
        }
      },

      // --- Calendar / Queue / History ---
      async loadAutopubCalendar() {
        const res = await this.apFetch('/publishing/tasks?limit=50');
        this.autopub.calendarTasks = Array.isArray(res) ? res : (res?.data || []);
      },

      async loadAutopubQueue() {
        const res = await this.apFetch('/publishing/tasks?status=PENDING&limit=30');
        this.autopub.queueTasks = Array.isArray(res) ? res : (res?.data || []);
      },

      async loadAutopubHistory() {
        const params = new URLSearchParams({ limit: '50' });
        if (this.autopub.historyFilters.platform) params.set('platform', this.autopub.historyFilters.platform);
        if (this.autopub.historyFilters.status) params.set('status', this.autopub.historyFilters.status);
        const res = await this.apFetch(`/publishing/tasks?${params.toString()}`);
        this.autopub.historyTasks = Array.isArray(res) ? res : (res?.data || []);
      },

      apOpenRescheduleModal(task) {
        let localDefault = '';
        if (task?.scheduledAt) {
          const d = new Date(task.scheduledAt);
          if (!Number.isNaN(d.getTime())) {
            const pad = n => String(n).padStart(2, '0');
            localDefault = `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
          }
        }
        this.autopub.rescheduleModal = {
          open: true,
          task,
          scheduledAt: localDefault,
          busy: false
        };
      },

      async apSubmitReschedule() {
        const m = this.autopub.rescheduleModal;
        if (!m.task || !m.scheduledAt) return;
        if (new Date(m.scheduledAt).getTime() <= Date.now()) {
          this.notify('Thời gian đổi lịch phải nằm trong tương lai.', 'error');
          return;
        }
        m.busy = true;
        try {
          await this.apFetch(`/publishing/tasks/${encodeURIComponent(m.task.id)}/reschedule`, {
            method: 'PATCH',
            body: JSON.stringify({ scheduledAt: new Date(m.scheduledAt).toISOString() })
          });
          m.open = false;
          this.notify('Đã cập nhật lịch đăng mới!', 'success');
          await this.loadAutopubQueue();
        } catch (e) {
          this.notify('Đổi lịch thất bại: ' + e.message, 'error');
        } finally {
          m.busy = false;
        }
      },

      async retryAutopubTask(id) {
        this.autopub.retryingTaskId = id;
        try {
          await this.apFetch(`/publishing/tasks/${encodeURIComponent(id)}/retry`, { method: 'POST' });
          this.notify('Đã kích hoạt thử lại task!', 'success');
          await this.loadAutopubHistory();
        } catch (e) {
          this.notify('Thử lại thất bại: ' + e.message, 'error');
        } finally {
          this.autopub.retryingTaskId = '';
        }
      },

      async cancelAutopubTask(id) {
        if (!window.confirm('Hủy lệnh đăng đang chờ trong hàng đợi?')) return;
        this.autopub.cancellingTaskId = id;
        try {
          await this.apFetch(`/publishing/tasks/${encodeURIComponent(id)}/cancel`, { method: 'POST' });
          this.notify('Đã hủy lệnh đăng.', 'success');
          await this.loadAutopubQueue();
        } catch (e) {
          this.notify('Hủy lệnh thất bại: ' + e.message, 'error');
        } finally {
          this.autopub.cancellingTaskId = '';
        }
      },

      // --- Settings ---
      async loadAutopubSettings() {
        const list = await this.apFetch('/settings/platform-configs');
        const arr = Array.isArray(list) ? list : [];
        this.autopub.platformConfigs = arr;
        const drafts = {};
        for (const cfg of arr) {
          const activeDb = (cfg.profiles || []).find(p => p.isActive) || null;
          drafts[cfg.platform] = {
            id: activeDb ? activeDb.id : '',
            label: activeDb ? (activeDb.label || '') : '',
            appId: activeDb ? (activeDb.appId || '') : '',
            appSecret: '',
            redirectUri: (activeDb && activeDb.redirectUri) || cfg.redirectUri || (cfg.envFallback && cfg.envFallback.redirectUri) || ''
          };
        }
        this.autopub.configDrafts = drafts;
      },

      apNewPlatformProfile(platform) {
        const cfg = (this.autopub.platformConfigs || []).find(c => c.platform === platform) || {};
        const defaultRedirect = cfg.redirectUri || (cfg.envFallback && cfg.envFallback.redirectUri) || '';
        this.autopub.configDrafts[platform] = {
          id: '',
          label: '',
          appId: '',
          appSecret: '',
          redirectUri: defaultRedirect
        };
      },

      apEditPlatformProfile(platform, profile) {
        this.autopub.configDrafts[platform] = {
          id: profile.id || '',
          label: profile.label || '',
          appId: profile.appId || '',
          appSecret: '',
          redirectUri: profile.redirectUri || ''
        };
      },

      async apSavePlatformConfig(platform) {
        const draft = this.autopub.configDrafts[platform] || {};
        if (!(draft.appId || '').trim()) {
          this.notify(`Vui lòng nhập App ID / Client ID cho ${platform}.`, 'error');
          return;
        }
        this.autopub.savingConfigPlatform = platform;
        try {
          await this.apFetch(`/settings/platform-configs/${encodeURIComponent(platform)}`, {
            method: 'PUT',
            body: JSON.stringify({
              id: (draft.id || '').trim() || undefined,
              label: (draft.label || '').trim() || undefined,
              appId: (draft.appId || '').trim(),
              appSecret: (draft.appSecret || '').trim() || undefined,
              redirectUri: (draft.redirectUri || '').trim() || undefined,
              isActive: true
            })
          });
          this.autopub.savedConfigPlatform = platform;
          this.notify(`Đã lưu hồ sơ OAuth ${platform} vào Database!`, 'success');
          setTimeout(() => {
            if (this.autopub.savedConfigPlatform === platform) this.autopub.savedConfigPlatform = '';
          }, 2500);
          await this.loadAutopubSettings();
        } catch (e) {
          this.notify(`Lỗi lưu cấu hình ${platform}: ${e.message}`, 'error');
        } finally {
          this.autopub.savingConfigPlatform = '';
        }
      },

      async apActivatePlatformConfig(platform, profileId) {
        try {
          await this.apFetch(`/settings/platform-configs/${encodeURIComponent(platform)}/${encodeURIComponent(profileId)}/activate`, {
            method: 'PATCH'
          });
          this.notify(`Đã kích hoạt hồ sơ OAuth ${platform}!`, 'success');
          await this.loadAutopubSettings();
        } catch (e) {
          this.notify(`Lỗi kích hoạt hồ sơ ${platform}: ${e.message}`, 'error');
        }
      },

      async apUseEnvPlatformConfig(platform) {
        try {
          await this.apFetch(`/settings/platform-configs/${encodeURIComponent(platform)}/use-env`, {
            method: 'POST'
          });
          this.notify(`Đã chuyển ${platform} về mặc định .env (vẫn giữ nguyên các hồ sơ DB)!`, 'success');
          await this.loadAutopubSettings();
        } catch (e) {
          this.notify(`Lỗi chuyển .env cho ${platform}: ${e.message}`, 'error');
        }
      },

      async apDeletePlatformConfig(platform, profileId = '') {
        if (profileId && !window.confirm(`Xóa hồ sơ OAuth này khỏi ${platform}?`)) return;
        try {
          const url = profileId
            ? `/settings/platform-configs/${encodeURIComponent(platform)}/${encodeURIComponent(profileId)}`
            : `/settings/platform-configs/${encodeURIComponent(platform)}`;
          await this.apFetch(url, { method: 'DELETE' });
          this.notify(profileId ? `Đã xóa hồ sơ OAuth ${platform}!` : `Đã xóa toàn bộ hồ sơ DB của ${platform} về .env!`, 'success');
          await this.loadAutopubSettings();
        } catch (e) {
          this.notify(`Lỗi xóa cấu hình ${platform}: ${e.message}`, 'error');
        }
      }
    }
  };
})();
