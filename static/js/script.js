// FinanceFlow frontend. Talks to the DB-backed API: the dashboard opens on the
// newest month, Analysis offers month/date views, Transactions can group by
// category, and every canvas is resized when its page is revealed (a chart
// created inside display:none renders 0x0 otherwise).

class FinanceApp {
    constructor() {
        this.apiBaseUrl = '/api';
        this.currentPage = 'dashboard';
        this.authState = { configured: false, authenticated: false };
        this.months = [];              // [{month, credits, debits, net, txns}] newest first
        this.selectedMonth = null;
        this.categories = [];          // names for filter dropdowns
        this.charts = {};              // every Chart instance, keyed by canvas id
        this.autoSyncTried = false;
        this.txnView = 'list';
        this.init();
    }

    init() {
        this.setupNavigation();
        this.setupEventListeners();
        this.setupCharts();
        this.setDefaultDates();
        this.reportAuthRedirectErrors();
        this.checkAuthStatus();
        this.refreshIcons();
    }

    refreshIcons() {
        setTimeout(() => { if (window.lucide) lucide.createIcons(); }, 50);
    }

    // ==================== Auth ====================

    reportAuthRedirectErrors() {
        const authError = new URLSearchParams(window.location.search).get('auth_error');
        if (!authError) return;
        const messages = {
            state_mismatch: 'Sign-in failed: security check did not match. Please try again.',
            access_denied: 'Sign-in was cancelled or denied.',
            token_exchange_failed: 'Sign-in failed while exchanging the token. Check the server logs.',
            verifier_missing: 'Sign-in session expired before Google redirected back. Please sign in again.',
            no_email: 'Sign-in succeeded but no email came back. Check the OAuth consent scopes.'
        };
        this.showNotification(messages[authError] || `Sign-in failed: ${authError}`, 'error');
        window.history.replaceState({}, document.title, window.location.pathname);
    }

    async checkAuthStatus() {
        try {
            const response = await fetch(`${this.apiBaseUrl}/auth/status`);
            this.authState = await response.json();
        } catch (error) {
            this.authState = { configured: false, authenticated: false };
        }
        this.renderAuthBlock();
        this.renderProfile();

        // Stored statements are local, so history renders whenever we have a
        // known account with rows -- a stale Gmail token must not blank the app.
        if (this.authState.authenticated || this.authState.has_data) {
            await this.loadMonths();
            this.loadCategories();
            this.loadOverview();
        }

        if (this.authState.authenticated) {
            this.triggerAutoSync();
        } else if (this.authState.reconnect_required) {
            this.setSyncStatus('Sign in again to sync new statements', true);
        } else {
            this.setSyncStatus('Not signed in', false);
        }
    }

    // The Gmail Extract page keeps its own sign-in block (setup help lives there)
    renderAuthBlock() {
        const block = document.getElementById('googleAuthBlock');
        const extractBtn = document.getElementById('extractBtn');
        if (!block) return;

        const { configured, authenticated, email } = this.authState;

        if (!configured) {
            block.innerHTML = `
                <div class="auth-setup-required">
                    <i data-lucide="alert-triangle"></i>
                    <div class="auth-setup-text">
                        <strong>Google sign-in not set up yet</strong>
                        <span>Add <code>client_secret.json</code> to the project root and restart.</span>
                    </div>
                    <button type="button" class="btn-secondary" onclick="showGoogleSetupHelp()">
                        Show setup steps
                    </button>
                </div>`;
        } else if (!authenticated) {
            // A known account with an unusable token needs a re-sign-in, not a
            // first-time setup: say which account, and that history is intact.
            const reconnect = this.authState.reconnect_required && email ? `
                <div class="auth-setup-required">
                    <i data-lucide="alert-triangle"></i>
                    <div class="auth-setup-text">
                        <strong>Gmail access expired for ${this.escape(email)}</strong>
                        <span>Your saved statements are still here. Sign in again to fetch new ones.</span>
                    </div>
                </div>` : '';
            block.innerHTML = reconnect + `
                <a class="google-signin-btn" href="/auth/google/login">
                    <svg class="google-icon" viewBox="0 0 18 18" aria-hidden="true">
                        <path fill="#4285F4" d="M17.64 9.2c0-.64-.06-1.25-.16-1.84H9v3.48h4.84a4.14 4.14 0 0 1-1.8 2.72v2.26h2.91c1.7-1.57 2.69-3.88 2.69-6.62z"/>
                        <path fill="#34A853" d="M9 18c2.43 0 4.47-.8 5.96-2.18l-2.91-2.26c-.81.54-1.84.86-3.05.86-2.34 0-4.32-1.58-5.03-3.7H.96v2.34A9 9 0 0 0 9 18z"/>
                        <path fill="#FBBC05" d="M3.97 10.71a5.41 5.41 0 0 1 0-3.42V4.96H.96a9 9 0 0 0 0 8.08l3.01-2.33z"/>
                        <path fill="#EA4335" d="M9 3.58c1.32 0 2.5.46 3.44 1.35l2.58-2.58C13.46.89 11.43 0 9 0A9 9 0 0 0 .96 4.96l3.01 2.33C4.68 5.17 6.66 3.58 9 3.58z"/>
                    </svg>
                    <span>${this.authState.reconnect_required && email ? 'Sign in again' : 'Sign in with Google'}</span>
                </a>
                <div class="help-text auth-help">
                    <i data-lucide="info"></i>
                    <span>Read-only access to find your SBI statement emails. <a href="#" onclick="showGoogleSetupHelp(); return false;">Setup details</a></span>
                </div>`;
        } else {
            block.innerHTML = `
                <div class="auth-signed-in">
                    <i data-lucide="check-circle"></i>
                    <div class="auth-signed-in-text">
                        <strong>Signed in</strong>
                        <span>${this.escape(email) || 'Google account connected'}</span>
                    </div>
                    <button type="button" class="btn-secondary" onclick="signOutGoogle()">Sign out</button>
                </div>`;
        }

        if (extractBtn) extractBtn.disabled = !authenticated;

        // Stored password? then the manual form's password field is optional
        const pwGroup = document.getElementById('pdfPasswordGroup');
        if (pwGroup && authenticated && this.authState.has_pdf_password) {
            const help = document.getElementById('pdfPasswordHelp');
            if (help) help.querySelector('span').textContent =
                'A saved password is on file — leave blank to reuse it.';
        }

        this.refreshIcons();
    }

    // ==================== Profile menu (#8, #9) ====================

    avatarMarkup(state, size) {
        // Google photo when available and chosen; uploaded file when chosen;
        // otherwise a CSS circle of initials -- no stock images, no network hit.
        const mode = state.avatar_mode || 'google';
        const initials = state.initials || '?';
        if (mode === 'google' && state.picture_url) {
            return `<img src="${this.escape(state.picture_url)}" alt="Profile" referrerpolicy="no-referrer">`;
        }
        if (mode === 'upload' && state.avatar_path) {
            return `<img src="${this.escape(state.avatar_path)}" alt="Profile">`;
        }
        return this.escape(initials);
    }

    renderProfile() {
        const s = this.authState;
        const headerAvatar = document.getElementById('headerAvatar');
        const menuAvatar = document.getElementById('menuAvatar');
        const items = document.getElementById('profileMenuItems');
        const signedOut = document.getElementById('profileMenuSignedOut');
        const name = document.getElementById('menuName');
        const emailEl = document.getElementById('menuEmail');

        if (!headerAvatar) return;

        // Knowing the account is enough to show the menu. Gating on a usable
        // Gmail token would hide the PDF password and avatar controls exactly
        // when the user needs them -- none of those depend on Gmail.
        if (s.email) {
            headerAvatar.innerHTML = this.avatarMarkup(s, 'sm');
            menuAvatar.innerHTML = this.avatarMarkup(s, 'lg');
            name.textContent = s.name || s.email || 'Signed in';
            emailEl.textContent = s.reconnect_required
                ? `${s.email} — Gmail access expired`
                : (s.email || '');
            if (items) items.hidden = false;
            if (signedOut) signedOut.hidden = true;

            const pwHint = document.getElementById('pdfPasswordHint');
            if (pwHint) pwHint.textContent = s.has_pdf_password ? 'Saved' : 'Not set';
            const avHint = document.getElementById('avatarModeHint');
            if (avHint) avHint.textContent =
                { google: 'Google', initials: 'Initials', upload: 'Upload' }[s.avatar_mode || 'google'];
            this.markActiveAvatarOption(s.avatar_mode || 'google');
        } else {
            headerAvatar.textContent = '?';
            headerAvatar.innerHTML = '<i data-lucide="user"></i>';
            name.textContent = 'Not signed in';
            emailEl.textContent = 'Sign in with Google to begin';
            if (items) items.hidden = true;
            if (signedOut) signedOut.hidden = false;
        }
        this.refreshIcons();
    }

    markActiveAvatarOption(mode) {
        document.querySelectorAll('.avatar-option').forEach(btn =>
            btn.classList.toggle('active', btn.dataset.mode === mode));
    }

    // ==================== Navigation ====================

    setupNavigation() {
        const navItems = document.querySelectorAll('.nav-item');
        const pages = document.querySelectorAll('.page');

        navItems.forEach(item => {
            item.addEventListener('click', () => {
                const targetPage = item.dataset.page;
                navItems.forEach(nav => nav.classList.remove('active'));
                item.classList.add('active');
                pages.forEach(page => page.classList.remove('active'));
                const targetElement = document.getElementById(targetPage);
                if (targetElement) targetElement.classList.add('active');

                document.querySelector('.page-title').textContent =
                    item.querySelector('span').textContent;
                this.currentPage = targetPage;
                this.onPageShown(targetPage);
                document.getElementById('sidebar').classList.remove('open');
            });
        });
    }

    onPageShown(page) {
        if (page === 'dashboard') {
            if (this.selectedMonth) this.loadMonthDetail(this.selectedMonth);
        } else if (page === 'analysis') {
            if (this.selectedMonth) this.loadMonthAnalysis(this.selectedMonth);
        } else if (page === 'transactions') {
            this.loadTransactionsTable();
        } else if (page === 'insights') {
            this.loadInsights();
            setTimeout(() => this.animateInsightCards(), 100);
        } else if (page === 'analytics') {
            this.loadOverview();
        }
        // Charts on a freshly revealed page were sized 0x0 while hidden.
        this.refreshChartsFor(page);
    }

    refreshChartsFor(page) {
        const pageEl = document.getElementById(page);
        if (!pageEl) return;
        setTimeout(() => {
            pageEl.querySelectorAll('canvas').forEach(cv => {
                const chart = this.charts[cv.id];
                if (chart) { chart.resize(); chart.update(); }
            });
        }, 60);
    }

    // ==================== Event wiring ====================

    setupEventListeners() {
        const gmailForm = document.getElementById('gmailForm');
        if (gmailForm) {
            gmailForm.addEventListener('submit', (e) => {
                e.preventDefault();
                this.handleGmailExtraction();
            });
        }

        this.setupUploadArea();

        const menuToggle = document.getElementById('menuToggle');
        const sidebar = document.getElementById('sidebar');
        if (menuToggle && sidebar) {
            menuToggle.addEventListener('click', () => sidebar.classList.toggle('open'));
        }

        // Profile dropdown open/close
        const avatarBtn = document.getElementById('avatarBtn');
        if (avatarBtn) {
            avatarBtn.addEventListener('click', (e) => {
                e.stopPropagation();
                this.toggleProfileMenu();
            });
        }

        // Avatar upload
        const avatarFile = document.getElementById('avatarFileInput');
        if (avatarFile) {
            avatarFile.addEventListener('change', (e) => this.uploadAvatar(e.target.files[0]));
        }

        // Dashboard month picker
        const dashMonth = document.getElementById('dashboardMonth');
        if (dashMonth) {
            dashMonth.addEventListener('change', (e) => {
                this.selectedMonth = e.target.value;
                this.loadMonthDetail(this.selectedMonth);
            });
        }

        // Analysis month picker + tabs
        const analysisMonth = document.getElementById('analysisMonth');
        if (analysisMonth) {
            analysisMonth.addEventListener('change', (e) => this.loadMonthAnalysis(e.target.value));
        }
        document.querySelectorAll('.tab-btn').forEach(btn => {
            btn.addEventListener('click', () => this.switchTab(btn.dataset.tab));
        });

        // Insights scope
        const insightsMonth = document.getElementById('insightsMonth');
        if (insightsMonth) {
            insightsMonth.addEventListener('change', () => this.loadInsights());
        }

        // Transactions filters + view toggle
        const applyBtn = document.getElementById('applyFiltersBtn');
        if (applyBtn) applyBtn.addEventListener('click', () => this.loadTransactionsTable());
        const clearBtn = document.getElementById('clearFiltersBtn');
        if (clearBtn) clearBtn.addEventListener('click', () => this.clearFilters());
        document.querySelectorAll('.toggle-btn').forEach(btn => {
            btn.addEventListener('click', () => this.switchTxnView(btn.dataset.view));
        });

        // Export + saved rules
        const exportBtn = document.getElementById('exportJsonBtn');
        if (exportBtn) exportBtn.addEventListener('click', () => this.exportJson());
        const rulesBtn = document.getElementById('manageRulesBtn');
        if (rulesBtn) rulesBtn.addEventListener('click', () => this.openRulesModal());
    }

    setupUploadArea() {
        const uploadArea = document.getElementById('uploadArea');
        const fileInput = document.getElementById('fileInput');
        if (!uploadArea || !fileInput) return;

        uploadArea.addEventListener('click', () => fileInput.click());
        uploadArea.addEventListener('dragover', (e) => {
            e.preventDefault();
            uploadArea.style.borderColor = 'var(--primary-color)';
            uploadArea.style.backgroundColor = 'rgba(99, 102, 241, 0.1)';
        });
        uploadArea.addEventListener('dragleave', () => {
            uploadArea.style.borderColor = 'var(--border-color)';
            uploadArea.style.backgroundColor = 'transparent';
        });
        uploadArea.addEventListener('drop', (e) => {
            e.preventDefault();
            uploadArea.style.borderColor = 'var(--border-color)';
            uploadArea.style.backgroundColor = 'transparent';
            this.handleFileUpload(e.dataTransfer.files);
        });
        fileInput.addEventListener('change', (e) => this.handleFileUpload(e.target.files));
    }

    setDefaultDates() {
        const today = new Date();
        const twoMonthsAgo = new Date(today.getFullYear(), today.getMonth() - 2, 1);
        const fromDateInput = document.getElementById('fromDate');
        const toDateInput = document.getElementById('toDate');
        if (fromDateInput) fromDateInput.value = twoMonthsAgo.toISOString().split('T')[0];
        if (toDateInput) toDateInput.value = today.toISOString().split('T')[0];
    }

    // ==================== Months + category dropdowns ====================

    async loadMonths() {
        try {
            const res = await fetch(`${this.apiBaseUrl}/analytics/months`);
            const data = await res.json();
            this.months = data.months || [];
        } catch (e) {
            this.months = [];
        }

        // Newest first; default selection is the latest month present.
        const optionsHtml = this.months
            .map(m => `<option value="${m.month}">${this.monthLabel(m.month)}</option>`)
            .join('');

        ['dashboardMonth', 'analysisMonth'].forEach(id => {
            const sel = document.getElementById(id);
            if (sel) sel.innerHTML = optionsHtml || '<option value="">No data yet</option>';
        });
        const insightsSel = document.getElementById('insightsMonth');
        if (insightsSel) {
            insightsSel.innerHTML = '<option value="">All time</option>' + optionsHtml;
        }
        const monthFilter = document.getElementById('monthFilter');
        if (monthFilter) {
            monthFilter.innerHTML = '<option value="">All Months</option>' + optionsHtml;
        }

        this.renderMonthlyBreakdown();

        if (this.months.length) {
            this.selectedMonth = this.months[0].month;
            const dashMonth = document.getElementById('dashboardMonth');
            if (dashMonth) dashMonth.value = this.selectedMonth;
            const anaMonth = document.getElementById('analysisMonth');
            if (anaMonth) anaMonth.value = this.selectedMonth;
            this.loadMonthDetail(this.selectedMonth);
        } else {
            this.setMonthNote('No statements yet — sync or upload to begin.');
        }
    }

    async loadCategories() {
        try {
            const res = await fetch(`${this.apiBaseUrl}/categories`);
            const data = await res.json();
            this.categories = data.categories || [];
        } catch (e) {
            this.categories = [];
        }
        const filter = document.getElementById('categoryFilter');
        if (filter) {
            filter.innerHTML = '<option value="">All Categories</option>' +
                this.categories.map(c => `<option value="${this.escape(c)}">${this.escape(c)}</option>`).join('');
        }
    }

    // ==================== Dashboard: selected month (#2) ====================

    async loadMonthDetail(month) {
        if (!month) return;
        this.setMonthNote('Loading ' + this.monthLabel(month) + '...');
        try {
            const res = await fetch(`${this.apiBaseUrl}/analytics/month/${month}`);
            const data = await res.json();
            this.renderMonthStats(data.summary);
            this.renderMonthCategoryChart(data.categories);
            this.renderTopMerchants(data.top_merchants);
            this.renderMonthDailyChart(data.daily);
            this.setMonthNote(`${data.summary.transactions} transactions`);
        } catch (e) {
            this.setMonthNote('Could not load this month.');
        }
        this.loadRecentTransactions(month);
    }

    renderMonthStats(s) {
        this.animateValue('#statIncome', s.credits || 0, '₹');
        this.animateValue('#statExpenses', s.debits || 0, '₹');
        this.animateValue('#statNet', s.net || 0, '₹', true);
        this.animateValue('#statTxns', s.transactions || 0, '');

        // Real month-over-month deltas (null when there is no prior month)
        this.renderDelta('deltaIncome', s.credits_delta_pct, 'up-good');
        this.renderDelta('deltaExpenses', s.debits_delta_pct, 'down-good');
        this.renderDelta('deltaNet', s.net_delta_pct, 'up-good');
        const deltaTxns = document.getElementById('deltaTxns');
        if (deltaTxns) {
            deltaTxns.textContent = s.previous_month
                ? `vs ${this.monthLabel(s.previous_month)}` : 'no prior month';
            deltaTxns.className = 'stat-change neutral';
        }
    }

    renderDelta(elId, pct, polarity) {
        const el = document.getElementById(elId);
        if (!el) return;
        if (pct === null || pct === undefined) {
            el.textContent = '--';
            el.className = 'stat-change neutral';
            return;
        }
        const sign = pct > 0 ? '+' : '';
        el.textContent = `${sign}${pct}%`;
        // For expenses a drop is good; for income/net a rise is good.
        let good;
        if (polarity === 'down-good') good = pct < 0;
        else good = pct > 0;
        if (pct === 0) el.className = 'stat-change neutral';
        else el.className = `stat-change ${good ? 'positive' : 'negative'}`;
    }

    renderMonthCategoryChart(breakdown) {
        const cats = (breakdown && breakdown.categories) || [];
        const sub = document.getElementById('monthCategorySub');
        if (sub) sub.textContent = breakdown ? `₹${this.formatCurrency(breakdown.total)} total` : '';
        this.upsertDoughnut('monthCategoryChart',
            cats.map(c => c.category), cats.map(c => c.total));
    }

    renderTopMerchants(merchants) {
        const container = document.getElementById('topMerchants');
        if (!container) return;
        if (!merchants || !merchants.length) {
            container.innerHTML = '<p class="empty-note">No debit merchants this month.</p>';
            return;
        }
        container.innerHTML = merchants.map(m => `
            <div class="merchant-row">
                <div class="merchant-icon" style="background:${this.getCategoryColor(m.category)}">
                    <i data-lucide="${this.getCategoryIcon(m.category)}"></i>
                </div>
                <div class="merchant-info">
                    <h4>${this.escape(m.payee)}</h4>
                    <p>${this.escape(m.category || 'Other')} • ${m.txns} txn${m.txns > 1 ? 's' : ''}</p>
                </div>
                <div class="merchant-amount">₹${this.formatCurrency(m.total)}</div>
            </div>`).join('');
        this.refreshIcons();
    }

    renderMonthDailyChart(daily) {
        const sub = document.getElementById('monthDailySub');
        if (sub) sub.textContent = daily && daily.length ? `${daily.length} active days` : '';
        this.upsertBar('monthDailyChart',
            (daily || []).map(d => this.dayLabel(d.txn_date)),
            [
                { label: 'Credits', data: (daily || []).map(d => d.credits), color: '#10b981' },
                { label: 'Debits', data: (daily || []).map(d => d.debits), color: '#ef4444' },
            ]);
    }

    renderMonthlyBreakdown() {
        const body = document.getElementById('monthlyBreakdownBody');
        if (!body) return;
        if (!this.months.length) {
            body.innerHTML = '<tr><td colspan="5" class="empty-note">No months yet.</td></tr>';
            return;
        }
        body.innerHTML = this.months.map(m => `
            <tr class="clickable-row" data-month="${m.month}">
                <td>${this.monthLabel(m.month)}</td>
                <td class="pos">₹${this.formatCurrency(m.credits)}</td>
                <td class="neg">₹${this.formatCurrency(m.debits)}</td>
                <td class="${m.net >= 0 ? 'pos' : 'neg'}">${this.signedMoney(m.net)}</td>
                <td>${m.txns}</td>
            </tr>`).join('');

        body.querySelectorAll('.clickable-row').forEach(row => {
            row.addEventListener('click', () => {
                const month = row.dataset.month;
                this.selectedMonth = month;
                const dashMonth = document.getElementById('dashboardMonth');
                if (dashMonth) dashMonth.value = month;
                this.loadMonthDetail(month);
                document.getElementById('dashboard').scrollIntoView({ behavior: 'smooth' });
            });
        });
    }

    async loadRecentTransactions(month) {
        const container = document.getElementById('recentTransactions');
        if (!container) return;
        try {
            const res = await fetch(`${this.apiBaseUrl}/transactions?month=${month}&limit=8`);
            const data = await res.json();
            const txns = data.transactions || [];
            const sub = document.getElementById('recentSub');
            if (sub) sub.textContent = this.monthLabel(month);
            if (!txns.length) {
                container.innerHTML = '<p class="empty-note">No transactions this month.</p>';
                return;
            }
            container.innerHTML = txns.map(t => this.transactionItemHtml(t)).join('');
            this.refreshIcons();
        } catch (e) {
            container.innerHTML = '<p class="empty-note">Could not load transactions.</p>';
        }
    }

    transactionItemHtml(t) {
        return `
            <div class="transaction-item">
                <div class="transaction-info">
                    <div class="transaction-icon" style="background:${this.getCategoryColor(t.Category)}">
                        <i data-lucide="${this.getCategoryIcon(t.Category)}"></i>
                    </div>
                    <div class="transaction-details">
                        <h4>${this.escape(t.Payee || t.Description || 'Transaction')}</h4>
                        <p>${this.escape(t.Category || 'Other')} • ${this.formatDate(t.Date)}</p>
                    </div>
                </div>
                <div class="transaction-amount ${t.Type ? t.Type.toLowerCase() : 'debit'}">
                    ${t.Type === 'Credit' ? '+' : '-'}₹${this.formatCurrency(t.Amount || 0)}
                </div>
            </div>`;
    }

    // ==================== Analysis section (#5) ====================

    switchTab(tab) {
        document.querySelectorAll('.tab-btn').forEach(b =>
            b.classList.toggle('active', b.dataset.tab === tab));
        document.querySelectorAll('.tab-panel').forEach(p =>
            p.classList.toggle('active', p.id === `tab-${tab}`));
        if (tab === 'monthwise' && this.selectedMonth) {
            this.loadMonthAnalysis(this.selectedMonth);
        }
        this.refreshChartsFor('analysis');
    }

    async loadMonthAnalysis(month) {
        if (!month) return;
        const anaMonth = document.getElementById('analysisMonth');
        if (anaMonth && anaMonth.value !== month) anaMonth.value = month;
        try {
            const res = await fetch(`${this.apiBaseUrl}/analytics/month/${month}`);
            const data = await res.json();
            this.renderMiniStats('analysisMonthStats', data.summary);
            this.upsertDoughnut('analysisMonthCategoryChart',
                data.categories.categories.map(c => c.category),
                data.categories.categories.map(c => c.total));
            this.upsertBar('analysisMonthDailyChart',
                data.daily.map(d => this.dayLabel(d.txn_date)),
                [
                    { label: 'Credits', data: data.daily.map(d => d.credits), color: '#10b981' },
                    { label: 'Debits', data: data.daily.map(d => d.debits), color: '#ef4444' },
                ]);
            this.loadAnalysisTxns('analysisMonthTxns', `month=${month}`, 'analysisMonthCount');
        } catch (e) {
            this.showNotification('Could not load month analysis', 'error');
        }
    }

    async loadDateAnalysis() {
        const from = document.getElementById('analysisFrom').value;
        const to = document.getElementById('analysisTo').value;
        if (!from || !to) {
            this.showNotification('Pick both a From and To date', 'error');
            return;
        }
        try {
            const res = await fetch(`${this.apiBaseUrl}/analytics/daily?from=${from}&to=${to}`);
            const data = await res.json();
            this.renderMiniStats('analysisRangeStats', {
                credits: data.summary.credits, debits: data.summary.debits,
                net: data.summary.net, transactions: data.summary.transactions,
            });
            this.upsertBar('analysisRangeDailyChart',
                data.daily.map(d => this.dayLabel(d.txn_date)),
                [
                    { label: 'Credits', data: data.daily.map(d => d.credits), color: '#10b981' },
                    { label: 'Debits', data: data.daily.map(d => d.debits), color: '#ef4444' },
                ]);
            this.upsertDoughnut('analysisRangeCategoryChart',
                data.categories.categories.map(c => c.category),
                data.categories.categories.map(c => c.total));
            this.loadAnalysisTxns('analysisRangeTxns', `from=${from}&to=${to}`, 'analysisRangeCount');
        } catch (e) {
            this.showNotification('Could not load date analysis', 'error');
        }
    }

    async loadAnalysisTxns(bodyId, query, countId) {
        try {
            const res = await fetch(`${this.apiBaseUrl}/transactions?${query}`);
            const data = await res.json();
            const txns = data.transactions || [];
            const body = document.getElementById(bodyId);
            if (body) body.innerHTML = txns.length
                ? txns.map(t => this.txnRowHtml(t)).join('')
                : '<tr><td colspan="5" class="empty-note">No transactions.</td></tr>';
            const count = document.getElementById(countId);
            if (count) count.textContent = `${txns.length} transactions`;
            this.refreshIcons();
        } catch (e) { /* ignore */ }
    }

    renderMiniStats(containerId, s) {
        const el = document.getElementById(containerId);
        if (!el) return;
        el.innerHTML = `
            <div class="mini-stat"><span>Credits</span><strong class="pos">₹${this.formatCurrency(s.credits || 0)}</strong></div>
            <div class="mini-stat"><span>Debits</span><strong class="neg">₹${this.formatCurrency(s.debits || 0)}</strong></div>
            <div class="mini-stat"><span>Net</span><strong class="${(s.net || 0) >= 0 ? 'pos' : 'neg'}">${this.signedMoney(s.net)}</strong></div>
            <div class="mini-stat"><span>Transactions</span><strong>${s.transactions || 0}</strong></div>`;
    }

    // ==================== Transactions (#6) ====================

    switchTxnView(view) {
        this.txnView = view;
        document.querySelectorAll('.toggle-btn').forEach(b =>
            b.classList.toggle('active', b.dataset.view === view));
        document.getElementById('transactionsListView').hidden = view !== 'list';
        document.getElementById('transactionsCategoryView').hidden = view !== 'category';
        this.loadTransactionsTable();
    }

    filterQuery() {
        const params = new URLSearchParams();
        const cat = document.getElementById('categoryFilter');
        const type = document.getElementById('typeFilter');
        const month = document.getElementById('monthFilter');
        const from = document.getElementById('fromDateFilter');
        const to = document.getElementById('toDateFilter');
        if (cat && cat.value) params.set('category', cat.value);
        if (type && type.value) params.set('type', type.value);
        if (month && month.value) params.set('month', month.value);
        if (from && from.value) params.set('from', from.value);
        if (to && to.value) params.set('to', to.value);
        return params.toString();
    }

    clearFilters() {
        ['categoryFilter', 'typeFilter', 'monthFilter', 'fromDateFilter', 'toDateFilter']
            .forEach(id => { const el = document.getElementById(id); if (el) el.value = ''; });
        this.loadTransactionsTable();
    }

    async loadTransactionsTable() {
        if (this.txnView === 'category') return this.loadCategoryView();

        const query = this.filterQuery();
        try {
            const res = await fetch(`${this.apiBaseUrl}/transactions?${query}`);
            const data = await res.json();
            const txns = data.transactions || [];
            const tbody = document.getElementById('transactionsBody');
            if (tbody) tbody.innerHTML = txns.length
                ? txns.map(t => this.txnRowHtml(t)).join('')
                : '<tr><td colspan="5" class="empty-note">No transactions match these filters.</td></tr>';
            this.setResultLine(data.metadata);
            this.refreshIcons();
        } catch (e) {
            this.showNotification('Could not load transactions', 'error');
        }
    }

    txnRowHtml(t) {
        const color = this.getCategoryColor(t.Category);
        return `
            <tr>
                <td>${this.formatDate(t.Date)}</td>
                <td class="desc-cell">${this.escape(t.Payee || t.Description || 'Transaction')}</td>
                <td>
                    <span class="category-badge" style="background:${color}20;color:${color}">
                        ${this.escape(t.Category || 'Other')}
                    </span>
                    <button class="recat-btn" title="Change category"
                        onclick='window.financeApp.openCategoryModal(${this.jsonAttr(t)})'>
                        <i data-lucide="pencil"></i>
                    </button>
                </td>
                <td>
                    <span class="type-badge ${t.Type ? t.Type.toLowerCase() : 'debit'}">
                        ${this.escape(t.Type || 'Debit')}
                    </span>
                </td>
                <td class="transaction-amount ${t.Type ? t.Type.toLowerCase() : 'debit'}">
                    ${t.Type === 'Credit' ? '+' : '-'}₹${this.formatCurrency(t.Amount || 0)}
                </td>
            </tr>`;
    }

    setResultLine(metadata) {
        const line = document.getElementById('txnResultLine');
        if (!line || !metadata) return;
        const fs = metadata.financial_summary || {};
        line.innerHTML = `
            <span>${metadata.total_transactions} transactions</span>
            <span class="pos">Credits ₹${this.formatCurrency(fs.total_credits || 0)}</span>
            <span class="neg">Debits ₹${this.formatCurrency(fs.total_debits || 0)}</span>
            <span class="${(fs.net_flow || 0) >= 0 ? 'pos' : 'neg'}">Net ${this.signedMoney(fs.net_flow)}</span>`;
    }

    async loadCategoryView() {
        const params = new URLSearchParams(this.filterQuery());
        // Category grouping is over debits; keep other filters (month/date) intact.
        params.set('type', 'Debit');
        const container = document.getElementById('categoryAccordion');
        if (!container) return;
        container.innerHTML = '<p class="empty-note">Loading…</p>';
        try {
            const res = await fetch(`${this.apiBaseUrl}/analytics/categories?${params.toString()}`);
            const data = await res.json();
            const cats = data.categories || [];
            if (!cats.length) {
                container.innerHTML = '<p class="empty-note">No spending to group.</p>';
                return;
            }
            container.innerHTML = cats.map((c, i) => {
                const color = this.getCategoryColor(c.category);
                return `
                <div class="cat-card" data-category="${this.escape(c.category)}" data-index="${i}">
                    <button class="cat-card-head" onclick="window.financeApp.toggleCatCard(${i})">
                        <span class="cat-dot" style="background:${color}"></span>
                        <span class="cat-name">${this.escape(c.category)}</span>
                        <span class="cat-meta">${c.txns} txns • ${c.pct}%</span>
                        <span class="cat-total neg">₹${this.formatCurrency(c.total)}</span>
                        <i data-lucide="chevron-down" class="cat-caret"></i>
                    </button>
                    <div class="cat-card-body" id="catBody${i}" hidden></div>
                </div>`;
            }).join('');
            this.refreshIcons();
        } catch (e) {
            container.innerHTML = '<p class="empty-note">Could not load categories.</p>';
        }
    }

    async toggleCatCard(index) {
        const card = document.querySelector(`.cat-card[data-index="${index}"]`);
        const body = document.getElementById(`catBody${index}`);
        if (!card || !body) return;
        const opening = body.hidden;
        card.classList.toggle('open', opening);
        body.hidden = !opening;
        if (!opening || body.dataset.loaded) return;

        const category = card.dataset.category;
        const params = new URLSearchParams(this.filterQuery());
        params.set('category', category);
        params.set('type', 'Debit');
        body.innerHTML = '<p class="empty-note">Loading…</p>';
        try {
            const res = await fetch(`${this.apiBaseUrl}/transactions?${params.toString()}`);
            const data = await res.json();
            const txns = data.transactions || [];
            body.innerHTML = `
                <table class="cat-txn-table">
                    <tbody>${txns.map(t => `
                        <tr>
                            <td>${this.formatDate(t.Date)}</td>
                            <td class="desc-cell">${this.escape(t.Payee || t.Description || 'Transaction')}</td>
                            <td class="transaction-amount debit">₹${this.formatCurrency(t.Amount || 0)}</td>
                            <td><button class="recat-btn" title="Change category"
                                onclick='window.financeApp.openCategoryModal(${this.jsonAttr(t)})'>
                                <i data-lucide="pencil"></i></button></td>
                        </tr>`).join('')}
                    </tbody>
                </table>`;
            body.dataset.loaded = '1';
            this.refreshIcons();
        } catch (e) {
            body.innerHTML = '<p class="empty-note">Could not load rows.</p>';
        }
    }

    // ==================== Category reassignment ====================

    openCategoryModal(txn) {
        const modal = document.getElementById('categoryModal');
        const target = document.getElementById('categoryModalTarget');
        const matchInput = document.getElementById('categoryModalMatch');
        const select = document.getElementById('categoryModalSelect');
        if (!modal) return;

        const merchant = txn.Payee || txn.Description || '';
        target.innerHTML = `Reassign <strong>${this.escape(merchant)}</strong>`;
        matchInput.value = merchant;
        select.innerHTML = this.categories
            .map(c => `<option value="${this.escape(c)}" ${c === txn.Category ? 'selected' : ''}>${this.escape(c)}</option>`)
            .join('');
        modal.classList.add('show');
        this.refreshIcons();
    }

    async saveCategoryRule() {
        const matchText = document.getElementById('categoryModalMatch').value.trim();
        const category = document.getElementById('categoryModalSelect').value;
        if (!matchText || !category) {
            this.showNotification('Enter text to match and pick a category', 'error');
            return;
        }
        try {
            const res = await fetch(`${this.apiBaseUrl}/categories/rule`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ match_text: matchText, category }),
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.error || 'Failed');
            this.showNotification(data.message || 'Category updated', 'success');
            closeCategoryModal();
            // Reflect the change everywhere the row might appear.
            await this.loadCategories();
            this.loadTransactionsTable();
            if (this.selectedMonth) this.loadMonthDetail(this.selectedMonth);
            this.loadOverview();
        } catch (e) {
            this.showNotification(`Error: ${e.message}`, 'error');
        }
    }

    // ==================== Export + saved rules ====================

    async exportJson() {
        // Let the browser handle the download so the filename from
        // Content-Disposition is used and a big payload never sits in memory.
        try {
            const res = await fetch(`${this.apiBaseUrl}/export`);
            if (!res.ok) {
                const err = await res.json().catch(() => ({}));
                this.showNotification(err.error || 'Export failed', 'error');
                return;
            }
            const blob = await res.blob();
            const name = (res.headers.get('content-disposition') || '')
                .match(/filename=([^;]+)/)?.[1]?.trim() || 'financeflow_analysis.json';
            const url = URL.createObjectURL(blob);
            const a = document.createElement('a');
            a.href = url;
            a.download = name;
            document.body.appendChild(a);
            a.click();
            a.remove();
            URL.revokeObjectURL(url);
            this.showNotification(`Exported ${name}`, 'success');
        } catch (e) {
            this.showNotification('Export failed', 'error');
        }
    }

    async openRulesModal() {
        const modal = document.getElementById('rulesModal');
        const list = document.getElementById('rulesList');
        if (!modal || !list) return;
        list.innerHTML = '<p class="empty-note">Loading…</p>';
        modal.classList.add('show');
        try {
            const res = await fetch(`${this.apiBaseUrl}/categories/rules`);
            const data = await res.json();
            const rules = data.rules || [];
            list.innerHTML = rules.length
                ? rules.map(r => `
                    <div class="rule-row">
                        <div class="rule-info">
                            <strong>${this.escape(r.match_text)}</strong>
                            <span>→ ${this.escape(r.category)}</span>
                        </div>
                        <button class="btn-mini" onclick="removeCategoryRule(${r.id})">Remove</button>
                    </div>`).join('')
                : '<p class="empty-note">No overrides yet. Change a category from the transaction list to add one.</p>';
        } catch (e) {
            list.innerHTML = '<p class="empty-note">Could not load rules.</p>';
        }
        this.refreshIcons();
    }

    async removeCategoryRule(ruleId) {
        try {
            const res = await fetch(`${this.apiBaseUrl}/categories/rule/${ruleId}`, { method: 'DELETE' });
            const data = await res.json();
            if (!res.ok) throw new Error(data.error || 'Failed');
            this.showNotification(data.message || 'Rule removed', 'success');
            await this.openRulesModal();
            await this.loadCategories();
            this.loadTransactionsTable();
            if (this.selectedMonth) this.loadMonthDetail(this.selectedMonth);
            this.loadOverview();
        } catch (e) {
            this.showNotification(`Error: ${e.message}`, 'error');
        }
    }

    // ==================== Insights ====================

    async loadInsights() {
        const scope = document.getElementById('insightsMonth');
        const q = scope && scope.value ? `?month=${scope.value}` : '';
        try {
            const res = await fetch(`${this.apiBaseUrl}/insights${q}`);
            if (res.ok) this.updateInsightsDisplay(await res.json());
        } catch (e) { /* ignore */ }
    }

    updateInsightsDisplay(insights) {
        const set = (id, val) => { const el = document.getElementById(id); if (el && val) el.textContent = val; };
        if (insights.spending_pattern) set('spendingInsight', insights.spending_pattern.insight);
        if (insights.budget_recommendation) set('budgetInsight', insights.budget_recommendation.insight);
        if (insights.savings_opportunity) set('savingsInsight', insights.savings_opportunity.insight);
        if (insights.financial_health) {
            this.animateHealthScore(insights.financial_health.score);
            set('healthInsight', insights.financial_health.insight);
        }
    }

    animateHealthScore(score) {
        const scoreText = document.querySelector('.score-text');
        const scoreFill = document.querySelector('.score-circle');
        if (!scoreText || !scoreFill) return;
        let currentScore = 0;
        const increment = Math.max(1, score / 50);
        const timer = setInterval(() => {
            currentScore += increment;
            if (currentScore >= score) { currentScore = score; clearInterval(timer); }
            scoreText.textContent = Math.round(currentScore);
            const degrees = currentScore * 3.6;
            scoreFill.style.background = `conic-gradient(var(--success-color) 0deg, var(--success-color) ${degrees}deg, var(--border-color) ${degrees}deg)`;
        }, 30);
    }

    animateInsightCards() {
        document.querySelectorAll('.insight-card').forEach((card, index) => {
            setTimeout(() => {
                card.style.transform = 'translateY(0)';
                card.style.opacity = '1';
            }, index * 150);
        });
    }

    // ==================== Analytics (#7) ====================

    async loadOverview() {
        try {
            const res = await fetch(`${this.apiBaseUrl}/analytics/overview`);
            const data = await res.json();

            // All-time trend (dashboard) + monthly comparison (analytics)
            const monthly = data.monthly || [];
            const labels = monthly.map(m => this.monthLabel(m.month));
            this.upsertLine('spendingChart', labels, [
                { label: 'Income', data: monthly.map(m => m.credits), color: '#10b981' },
                { label: 'Expenses', data: monthly.map(m => m.debits), color: '#ef4444' },
            ]);
            this.upsertBar('monthlyChart', labels, [
                { label: 'Income', data: monthly.map(m => m.credits), color: '#10b981' },
                { label: 'Expenses', data: monthly.map(m => m.debits), color: '#ef4444' },
            ]);

            // Dashboard all-time category doughnut
            const cats = data.categories || [];
            this.upsertDoughnut('categoryChart',
                cats.map(c => c.category), cats.map(c => c.total));

            // Transaction volume by weekday (the previously-dead canvas)
            const dow = data.day_of_week || [];
            this.upsertBar('volumeChart', dow.map(d => d.day), [
                { label: 'Transactions', data: dow.map(d => d.txns), color: '#6366f1' },
            ]);

            // Balance trend
            const bal = data.balance || [];
            this.upsertLine('balanceChart', bal.map(b => this.dayLabel(b.txn_date)), [
                { label: 'Balance', data: bal.map(b => b.balance), color: '#06b6d4', fill: true },
            ], { pointRadius: 0 });

            this.renderCategoryTrend(monthly);
        } catch (e) { /* ignore */ }
    }

    // Stacked bars: top-6 categories per month. Needs a per-month category call,
    // so we reuse the month detail endpoint for the months we already know.
    async renderCategoryTrend(monthly) {
        if (!monthly.length) return;
        const months = monthly.map(m => m.month);
        try {
            const results = await Promise.all(
                months.map(m => fetch(`${this.apiBaseUrl}/analytics/categories?month=${m}`).then(r => r.json()))
            );
            // Rank categories by total across the window, keep the top 6.
            const totals = {};
            results.forEach(r => (r.categories || []).forEach(c => {
                totals[c.category] = (totals[c.category] || 0) + c.total;
            }));
            const top = Object.entries(totals).sort((a, b) => b[1] - a[1]).slice(0, 6).map(e => e[0]);
            const palette = ['#6366f1', '#8b5cf6', '#06b6d4', '#10b981', '#f59e0b', '#ef4444'];
            const datasets = top.map((cat, i) => ({
                label: cat,
                data: results.map(r => {
                    const found = (r.categories || []).find(c => c.category === cat);
                    return found ? found.total : 0;
                }),
                color: palette[i % palette.length],
            }));
            this.upsertBar('categoryTrendChart', months.map(m => this.monthLabel(m)), datasets, { stacked: true });
        } catch (e) { /* ignore */ }
    }

    // ==================== Chart helpers ====================

    setupCharts() {
        // Instances are created lazily by the upsert* helpers so a canvas that is
        // still hidden does not get locked at 0x0. Nothing to pre-build here.
        this.chartDefaults = {
            responsive: true,
            maintainAspectRatio: false,
            plugins: {
                legend: { labels: { color: '#cbd5e1', font: { size: 12, family: 'Inter' } } },
            },
            scales: {
                x: { ticks: { color: '#64748b', font: { family: 'Inter' } }, grid: { color: 'rgba(71,85,105,0.3)' } },
                y: { ticks: { color: '#64748b', font: { family: 'Inter' } }, grid: { color: 'rgba(71,85,105,0.3)' } },
            },
        };
    }

    upsertLine(id, labels, series, opts = {}) {
        const ctx = document.getElementById(id);
        if (!ctx) return;
        const datasets = series.map(s => ({
            label: s.label,
            data: s.data,
            borderColor: s.color,
            backgroundColor: s.fill ? this.alpha(s.color, 0.12) : 'transparent',
            tension: 0.35,
            fill: !!s.fill,
            borderWidth: 2.5,
            pointRadius: opts.pointRadius !== undefined ? opts.pointRadius : 2,
        }));
        if (this.charts[id]) {
            this.charts[id].data.labels = labels;
            this.charts[id].data.datasets = datasets;
            this.charts[id].update();
            return;
        }
        this.charts[id] = new Chart(ctx, {
            type: 'line',
            data: { labels, datasets },
            options: this.chartDefaults,
        });
    }

    upsertBar(id, labels, series, opts = {}) {
        const ctx = document.getElementById(id);
        if (!ctx) return;
        const datasets = series.map(s => ({
            label: s.label,
            data: s.data,
            backgroundColor: s.color,
            borderRadius: 4,
            borderSkipped: false,
        }));
        const options = JSON.parse(JSON.stringify(this.chartDefaults));
        if (opts.stacked) { options.scales.x.stacked = true; options.scales.y.stacked = true; }
        if (this.charts[id]) {
            this.charts[id].data.labels = labels;
            this.charts[id].data.datasets = datasets;
            this.charts[id].options = options;
            this.charts[id].update();
            return;
        }
        this.charts[id] = new Chart(ctx, { type: 'bar', data: { labels, datasets }, options });
    }

    upsertDoughnut(id, labels, data) {
        const ctx = document.getElementById(id);
        if (!ctx) return;
        const colors = labels.map(l => this.getCategoryColor(l));
        if (this.charts[id]) {
            this.charts[id].data.labels = labels;
            this.charts[id].data.datasets[0].data = data;
            this.charts[id].data.datasets[0].backgroundColor = colors;
            this.charts[id].update();
            return;
        }
        this.charts[id] = new Chart(ctx, {
            type: 'doughnut',
            data: { labels, datasets: [{ data, backgroundColor: colors, borderWidth: 0 }] },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                plugins: {
                    legend: {
                        position: 'bottom',
                        labels: { color: '#cbd5e1', padding: 14, font: { size: 11, family: 'Inter' }, boxWidth: 12 },
                    },
                },
            },
        });
    }

    // ==================== Sync (#4) ====================

    async triggerAutoSync() {
        if (this.autoSyncTried) return;
        this.autoSyncTried = true;
        try {
            const res = await fetch(`${this.apiBaseUrl}/sync/auto`, { method: 'POST' });
            const data = await res.json();
            if (!res.ok) {
                // Never report "up to date" for a sync that never ran.
                this.setSyncStatus(data.error || 'Sync unavailable', true);
                return;
            }
            if (data.need_password) {
                this.setSyncStatus('Add your PDF password to sync', true);
                this.openProfileMenuToPassword();
                return;
            }
            if (data.status === 'processing') {
                this.setSyncStatus(`Syncing ${data.from_date} → ${data.to_date}…`, true);
                this.pollSync();
            } else {
                this.setSyncStatus('Up to date', true);
            }
        } catch (e) {
            this.setSyncStatus('Sync unavailable', true);
        }
    }

    async runFullResync() {
        try {
            const res = await fetch(`${this.apiBaseUrl}/sync/full`, { method: 'POST' });
            const data = await res.json();
            if (!res.ok) {
                // A rejected request must not be announced as a started resync.
                this.setSyncStatus(data.error || 'Resync unavailable', true);
                this.showNotification(data.error || 'Could not start resync', 'error');
                return;
            }
            if (data.need_password) {
                this.showNotification('Add your PDF password first (profile menu)', 'error');
                this.openProfileMenuToPassword();
                return;
            }
            this.setSyncStatus('Full resync running…', true);
            this.showNotification('Full resync started', 'info');
            this.pollSync();
        } catch (e) {
            this.showNotification('Could not start resync', 'error');
        }
    }

    async pollSync() {
        const poll = async () => {
            try {
                const res = await fetch(`${this.apiBaseUrl}/status`);
                const status = await res.json();
                if (status.status === 'processing') {
                    this.setSyncStatus(status.message || 'Syncing…', true);
                    setTimeout(poll, 1500);
                } else if (status.status === 'completed') {
                    this.setSyncStatus(status.message || 'Sync complete', true);
                    this.showNotification(status.message || 'Sync complete', 'success');
                    await this.loadMonths();
                    this.loadCategories();
                    this.loadOverview();
                } else if (status.status === 'error') {
                    this.setSyncStatus('Sync failed', true);
                    this.showNotification(`Sync error: ${status.error}`, 'error');
                }
            } catch (e) {
                setTimeout(poll, 2500);
            }
        };
        poll();
    }

    setSyncStatus(text, enableResync) {
        const el = document.getElementById('syncStatusText');
        if (el) el.textContent = text;
        const btn = document.getElementById('fullResyncBtn');
        if (btn) btn.disabled = !enableResync;
    }

    // ==================== Gmail extract + upload ====================

    async handleGmailExtraction() {
        try {
            if (!this.authState.authenticated) throw new Error('Please sign in with Google first');
            const formData = {
                from_date: document.getElementById('fromDate').value,
                to_date: document.getElementById('toDate').value,
                pdf_password: document.getElementById('pdfPassword').value,
            };
            if (!formData.from_date || !formData.to_date) {
                throw new Error('Please choose both dates');
            }
            this.showProgressCard();
            const response = await fetch(`${this.apiBaseUrl}/gmail-extract`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(formData),
            });
            const result = await response.json();
            if (response.ok && result.need_password) {
                this.hideProgressCard();
                throw new Error('A PDF password is required — enter it above or save one in your profile.');
            } else if (response.ok) {
                this.showNotification('Gmail extraction started!', 'success');
                this.startProgressPolling();
            } else if (response.status === 401) {
                await this.checkAuthStatus();
                throw new Error('Your Google session expired. Please sign in again.');
            } else {
                throw new Error(result.error || 'Failed to start Gmail extraction');
            }
        } catch (error) {
            this.showNotification(`Error: ${error.message}`, 'error');
            this.hideProgressCard();
        }
    }

    showProgressCard() {
        const formCard = document.getElementById('gmailFormCard');
        const progressCard = document.getElementById('progressCard');
        if (formCard) formCard.style.display = 'none';
        if (progressCard) { progressCard.style.display = 'block'; this.updateProgress(0, 'Starting...', 1); }
    }

    hideProgressCard() {
        const formCard = document.getElementById('gmailFormCard');
        const progressCard = document.getElementById('progressCard');
        if (progressCard) progressCard.style.display = 'none';
        if (formCard) formCard.style.display = 'block';
    }

    updateProgress(percentage, message, activeStep = 0) {
        const fill = document.getElementById('progressFill');
        const text = document.getElementById('progressText');
        const statusEl = document.getElementById('progressStatus');
        if (fill) fill.style.width = `${percentage}%`;
        if (text) text.textContent = `${Math.round(percentage)}%`;
        if (statusEl) statusEl.textContent = message;
        document.querySelectorAll('.step').forEach((step, index) => {
            step.classList.remove('active', 'completed');
            if (index + 1 < activeStep) step.classList.add('completed');
            else if (index + 1 === activeStep) step.classList.add('active');
        });
    }

    async startProgressPolling() {
        const poll = async () => {
            try {
                const response = await fetch(`${this.apiBaseUrl}/status`);
                const status = await response.json();
                let activeStep = 1;
                if (status.progress >= 25) activeStep = 2;
                if (status.progress >= 50) activeStep = 3;
                if (status.progress >= 75) activeStep = 4;
                this.updateProgress(status.progress, status.message, activeStep);
                if (status.status === 'completed') {
                    this.showResults(status.message);
                    await this.loadMonths();
                    this.loadCategories();
                    this.loadOverview();
                } else if (status.status === 'error') {
                    this.showNotification(`Error: ${status.error}`, 'error');
                    this.hideProgressCard();
                } else if (status.status === 'processing') {
                    setTimeout(poll, 1000);
                }
            } catch (error) {
                setTimeout(poll, 2000);
            }
        };
        poll();
    }

    showResults(message) {
        const progressCard = document.getElementById('progressCard');
        const resultsSection = document.getElementById('resultsSection');
        if (progressCard) progressCard.style.display = 'none';
        if (resultsSection) resultsSection.style.display = 'block';
        const msg = document.getElementById('resultsMessage');
        if (msg && message) msg.textContent = message;
        this.showNotification('Extraction completed successfully!', 'success');
    }

    async handleFileUpload(files) {
        try {
            this.showNotification('Uploading files...', 'info');
            const formData = new FormData();
            for (let i = 0; i < files.length; i++) formData.append('files[]', files[i]);
            const response = await fetch(`${this.apiBaseUrl}/upload`, { method: 'POST', body: formData });
            const result = await response.json();
            if (response.ok) {
                this.showNotification(result.message, 'success');
                closeModal();
                this.startProgressPolling();
                setTimeout(async () => {
                    await this.loadMonths();
                    this.loadCategories();
                    this.loadOverview();
                }, 2500);
            } else {
                throw new Error(result.error);
            }
        } catch (error) {
            this.showNotification(`Upload error: ${error.message}`, 'error');
        }
    }

    // ==================== Profile actions ====================

    toggleProfileMenu(force) {
        const menu = document.getElementById('profileMenu');
        const btn = document.getElementById('avatarBtn');
        if (!menu) return;
        const open = force !== undefined ? force : !menu.classList.contains('open');
        menu.classList.toggle('open', open);
        if (btn) btn.setAttribute('aria-expanded', String(open));
    }

    openProfileMenuToPassword() {
        this.toggleProfileMenu(true);
        const panel = document.getElementById('pdfPasswordPanel');
        if (panel) panel.classList.add('open');
    }

    async openProfileDetails() {
        const modal = document.getElementById('profileModal');
        const body = document.getElementById('profileModalBody');
        if (!modal) return;
        modal.classList.add('show');
        try {
            const res = await fetch(`${this.apiBaseUrl}/profile`);
            const p = await res.json();
            if (!res.ok) throw new Error(p.error || 'Not signed in');
            body.innerHTML = `
                <div class="profile-detail-head">
                    <span class="avatar avatar-lg">${this.avatarMarkup(p, 'lg')}</span>
                    <div>
                        <strong>${this.escape(p.name || 'Google account')}</strong>
                        <span>${this.escape(p.email || '')}</span>
                    </div>
                </div>
                <div class="detail-grid">
                    <div class="detail-cell"><span>Statements</span><strong>${p.stats.statements}</strong></div>
                    <div class="detail-cell"><span>Transactions</span><strong>${p.stats.transactions}</strong></div>
                    <div class="detail-cell"><span>PDF password</span><strong>${p.has_pdf_password ? (p.pdf_password_masked || 'Saved') : 'Not set'}</strong></div>
                    <div class="detail-cell"><span>Last sync</span><strong>${p.last_sync_at ? this.formatDate(p.last_sync_at) : 'Never'}</strong></div>
                </div>
                <h4 class="detail-subhead">What this app accesses</h4>
                <ul class="access-list">
                    ${(p.access || []).map(a => `<li><i data-lucide="check"></i>${this.escape(a)}</li>`).join('')}
                </ul>`;
            this.refreshIcons();
        } catch (e) {
            body.innerHTML = `<p class="empty-note">${this.escape(e.message)}</p>`;
        }
    }

    async savePdfPassword() {
        const input = document.getElementById('pdfPasswordInput');
        const password = input.value.trim();
        if (!password) { this.showNotification('Enter a password to save', 'error'); return; }
        try {
            const res = await fetch(`${this.apiBaseUrl}/profile/pdf-password`, {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ password }),
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.error || 'Failed');
            input.value = '';
            this.authState.has_pdf_password = true;
            document.getElementById('pdfPasswordHint').textContent = 'Saved';
            this.showNotification('PDF password saved', 'success');
            // A first sync may have been waiting on this.
            this.autoSyncTried = false;
            this.triggerAutoSync();
        } catch (e) {
            this.showNotification(`Error: ${e.message}`, 'error');
        }
    }

    async clearPdfPassword() {
        try {
            const res = await fetch(`${this.apiBaseUrl}/profile/pdf-password`, {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ password: '' }),
            });
            if (!res.ok) throw new Error('Failed');
            this.authState.has_pdf_password = false;
            document.getElementById('pdfPasswordHint').textContent = 'Not set';
            this.showNotification('PDF password cleared', 'success');
        } catch (e) {
            this.showNotification(`Error: ${e.message}`, 'error');
        }
    }

    async setAvatarMode(mode) {
        try {
            const form = new FormData();
            form.append('mode', mode);
            const res = await fetch(`${this.apiBaseUrl}/profile/avatar`, { method: 'POST', body: form });
            const data = await res.json();
            if (!res.ok) throw new Error(data.error || 'Failed');
            this.authState.avatar_mode = data.avatar_mode;
            if (data.avatar_path) this.authState.avatar_path = data.avatar_path;
            this.renderProfile();
            this.showNotification('Profile image updated', 'success');
        } catch (e) {
            this.showNotification(`Error: ${e.message}`, 'error');
        }
    }

    async uploadAvatar(file) {
        if (!file) return;
        try {
            const form = new FormData();
            form.append('mode', 'upload');
            form.append('avatar', file);
            const res = await fetch(`${this.apiBaseUrl}/profile/avatar`, { method: 'POST', body: form });
            const data = await res.json();
            if (!res.ok) throw new Error(data.error || 'Upload failed');
            this.authState.avatar_mode = 'upload';
            this.authState.avatar_path = data.avatar_path;
            this.renderProfile();
            this.showNotification('Profile image uploaded', 'success');
        } catch (e) {
            this.showNotification(`Error: ${e.message}`, 'error');
        }
    }

    // ==================== Formatting helpers ====================

    monthLabel(month) {
        if (!month) return '';
        const [y, m] = month.split('-');
        const names = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
        return `${names[parseInt(m, 10) - 1]} ${y}`;
    }

    dayLabel(dateStr) {
        if (!dateStr) return '';
        const d = new Date(dateStr);
        if (isNaN(d)) return dateStr;
        return d.toLocaleDateString('en-IN', { day: 'numeric', month: 'short' });
    }

    setMonthNote(text) {
        const el = document.getElementById('monthBarNote');
        if (el) el.textContent = text;
    }

    animateValue(selector, targetValue, prefix = '', signed = false) {
        const element = document.querySelector(selector);
        if (!element) return;
        // formatCurrency strips the sign, so a negative net flow needs it back.
        const sign = signed && targetValue < 0 ? '-' : '';
        const duration = 900;
        const startTime = performance.now();
        const start = 0;
        const step = (now) => {
            const t = Math.min(1, (now - startTime) / duration);
            const value = start + (targetValue - start) * (1 - Math.pow(1 - t, 3));
            element.textContent = sign + prefix + this.formatCurrency(value);
            if (t < 1) requestAnimationFrame(step);
            else element.textContent = sign + prefix + this.formatCurrency(targetValue);
        };
        requestAnimationFrame(step);
    }

    formatCurrency(amount) {
        return new Intl.NumberFormat('en-IN', {
            minimumFractionDigits: 0,
            maximumFractionDigits: 0,
        }).format(Math.abs(amount || 0));
    }

    // Hex colour to rgba, for chart fills under a line.
    alpha(hex, opacity) {
        const m = /^#?([a-f\d]{2})([a-f\d]{2})([a-f\d]{2})$/i.exec(hex || '');
        if (!m) return hex;
        const [r, g, b] = [m[1], m[2], m[3]].map(h => parseInt(h, 16));
        return `rgba(${r}, ${g}, ${b}, ${opacity})`;
    }

    // Net figures can be negative; keep the sign outside the rupee symbol.
    signedMoney(amount) {
        const v = amount || 0;
        return `${v < 0 ? '-' : ''}₹${this.formatCurrency(v)}`;
    }

    getCategoryColor(category) {
        const colors = {
            'Food & Dining': '#ef4444',
            'Groceries': '#f97316',
            'Shopping': '#8b5cf6',
            'Transport': '#06b6d4',
            'Income': '#10b981',
            'Entertainment': '#f59e0b',
            'Utilities': '#84cc16',
            'Healthcare': '#ec4899',
            'Education': '#6366f1',
            'Investment': '#22d3ee',
            'Rent & Housing': '#a855f7',
            'Government & Taxes': '#64748b',
            'Cash Withdrawal': '#eab308',
            'Transfer / P2P': '#94a3b8',
            'Self Transfer': '#38bdf8',
            'Other': '#64748b',
        };
        return colors[category] || '#64748b';
    }

    getCategoryIcon(category) {
        const icons = {
            'Food & Dining': 'utensils',
            'Groceries': 'shopping-cart',
            'Shopping': 'shopping-bag',
            'Transport': 'car',
            'Income': 'trending-up',
            'Entertainment': 'play-circle',
            'Utilities': 'zap',
            'Healthcare': 'heart',
            'Education': 'book-open',
            'Investment': 'line-chart',
            'Rent & Housing': 'home',
            'Government & Taxes': 'landmark',
            'Cash Withdrawal': 'banknote',
            'Transfer / P2P': 'arrow-left-right',
            'Self Transfer': 'repeat',
            'Other': 'circle',
        };
        return icons[category] || 'circle';
    }

    formatDate(dateString) {
        if (!dateString) return 'N/A';
        try {
            return new Date(dateString).toLocaleDateString('en-IN', {
                year: 'numeric', month: 'short', day: 'numeric',
            });
        } catch {
            return dateString;
        }
    }

    escape(value) {
        if (value === null || value === undefined) return '';
        return String(value)
            .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
    }

    // Embed a transaction as a single-quoted onclick argument safely.
    jsonAttr(obj) {
        return JSON.stringify({
            Payee: obj.Payee, Description: obj.Description, Category: obj.Category,
        }).replace(/'/g, '&#39;');
    }

    showNotification(message, type = 'info') {
        document.querySelectorAll('.notification').forEach(n => n.remove());
        const notification = document.createElement('div');
        notification.className = `notification ${type}`;
        notification.textContent = message;
        document.body.appendChild(notification);
        setTimeout(() => {
            notification.style.animation = 'slideOutRight 0.3s ease-in';
            setTimeout(() => { if (notification.parentNode) notification.remove(); }, 300);
        }, 4000);
    }
}

// ==================== Global functions (onclick handlers) ====================

function showGoogleSetupHelp() { document.getElementById('helpModal').classList.add('show'); }
function closeHelpModal() { document.getElementById('helpModal').classList.remove('show'); }

async function signOutGoogle() {
    try {
        const response = await fetch('/api/auth/logout', { method: 'POST' });
        if (!response.ok) throw new Error('Sign out failed');
        window.financeApp.toggleProfileMenu(false);
        await window.financeApp.checkAuthStatus();
        window.financeApp.showNotification('Signed out of Google', 'success');
    } catch (error) {
        window.financeApp.showNotification(`Error: ${error.message}`, 'error');
    }
}

async function switchGoogleAccount() {
    try {
        const res = await fetch('/api/auth/switch-account', { method: 'POST' });
        const data = await res.json();
        window.location.href = data.redirect || '/auth/google/login';
    } catch (e) {
        window.financeApp.showNotification('Could not switch account', 'error');
    }
}

function openUploadModal() { document.getElementById('uploadModal').classList.add('show'); }
function closeModal() { document.getElementById('uploadModal').classList.remove('show'); }
function openProfileDetails() { window.financeApp.openProfileDetails(); }
function closeProfileDetails() { document.getElementById('profileModal').classList.remove('show'); }
function closeCategoryModal() { document.getElementById('categoryModal').classList.remove('show'); }
function closeRulesModal() { document.getElementById('rulesModal').classList.remove('show'); }
function removeCategoryRule(id) { window.financeApp.removeCategoryRule(id); }
function saveCategoryRule() { window.financeApp.saveCategoryRule(); }
function savePdfPassword() { window.financeApp.savePdfPassword(); }
function clearPdfPassword() { window.financeApp.clearPdfPassword(); }
function setAvatarMode(mode) { window.financeApp.setAvatarMode(mode); }
function runFullResync() { window.financeApp.runFullResync(); }

function toggleProfilePanel(panelId) {
    const panel = document.getElementById(panelId);
    if (!panel) return;
    // Only one inline panel open at a time
    document.querySelectorAll('.profile-panel').forEach(p => {
        if (p.id !== panelId) p.classList.remove('open');
    });
    panel.classList.toggle('open');
}

function viewDashboard() { document.querySelector('[data-page="dashboard"]').click(); }
function viewTransactions() { document.querySelector('[data-page="transactions"]').click(); }
function viewAnalysis() { document.querySelector('[data-page="analysis"]').click(); }
function viewCategories() {
    document.querySelector('[data-page="transactions"]').click();
    setTimeout(() => window.financeApp.switchTxnView('category'), 100);
}

// Initialize app
document.addEventListener('DOMContentLoaded', () => {
    window.financeApp = new FinanceApp();
});

// Close modals + profile menu when clicking outside
document.addEventListener('click', (e) => {
    document.querySelectorAll('.modal').forEach(modal => {
        if (e.target === modal) modal.classList.remove('show');
    });
    const profile = document.getElementById('userProfile');
    if (profile && !profile.contains(e.target)) {
        window.financeApp && window.financeApp.toggleProfileMenu(false);
    }
});
