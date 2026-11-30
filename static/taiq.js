document.addEventListener('DOMContentLoaded', () => {

    const today      = new Date();
    let calYear      = today.getFullYear();
    let calMonth     = today.getMonth();
    let selectedDate = null;
    // Map of date → status for calendar dots
    let dateStatuses = {};
    let pollTimer    = null;
    let allTenders   = [];
    let currentRunId = null;

    const calGrid        = document.getElementById('cal-grid');
    const calLabel       = document.getElementById('cal-month-label');
    const runningBanner  = document.getElementById('running-banner');
    const trbProgressTxt = document.getElementById('trb-progress-text');
    const trbKwNum       = document.getElementById('trb-kw-num');
    const trbTdNum       = document.getElementById('trb-td-num');
    const trbStopBtn     = document.getElementById('trb-stop-btn');
    const emptyState     = document.getElementById('taiq-empty-state');
    const runSummary     = document.getElementById('taiq-run-summary');
    const filterRow      = document.getElementById('taiq-filter-row');
    const tendersGrid    = document.getElementById('taiq-tenders-grid');
    const filterKw       = document.getElementById('taiq-filter-kw');
    const countLbl       = document.getElementById('taiq-count-lbl');

    const isSuperadmin  = getUser()?.role === 'superadmin';
    const canSeeLogs    = hasRole('admin');   // admin + superadmin
    const triggerBar    = document.getElementById('taiq-trigger-bar');
    const ttbRunBtn     = document.getElementById('ttb-run-btn');

    // ── Logs panel refs ────────────────────────────────────────────────────
    const logsCard      = document.getElementById('taiq-logs-card');
    const logsBody      = document.getElementById('tlc-body');
    const logsLines     = document.getElementById('tlc-lines');
    const logsLiveBadge = document.getElementById('tlc-live-badge');
    const logsToggleBtn = document.getElementById('tlc-toggle-btn');
    let logPollTimer    = null;
    let logsVisible     = true;
    let lastLogRunId    = null;

    if (canSeeLogs) {
        logsCard.classList.remove('hidden');
        logsToggleBtn.addEventListener('click', () => {
            logsVisible = !logsVisible;
            logsBody.style.display = logsVisible ? '' : 'none';
            logsToggleBtn.textContent = logsVisible ? 'Hide' : 'Show';
        });
    }

    document.getElementById('cal-prev').addEventListener('click', () => {
        calMonth--;
        if (calMonth < 0) { calMonth = 11; calYear--; }
        renderCalendar();
    });
    document.getElementById('cal-next').addEventListener('click', () => {
        calMonth++;
        if (calMonth > 11) { calMonth = 0; calYear++; }
        renderCalendar();
    });

    filterKw.addEventListener('input', applyFilter);

    // ── Trigger bar (superadmin only) ─────────────────────────────────────
    if (isSuperadmin) {
        triggerBar.classList.remove('hidden');
        ttbRunBtn.addEventListener('click', async () => {
            if (!confirm('Trigger a manual TAiQ scrape run now?')) return;
            ttbRunBtn.disabled = true;
            ttbRunBtn.textContent = '⏳ Starting…';
            try {
                const res = await authFetch('/taiq/run', { method: 'POST' });
                if (!res) { ttbRunBtn.disabled = false; ttbRunBtn.textContent = '▶ Run Now'; return; }
                const data = await res.json();
                if (data.ok) {
                    ttbRunBtn.textContent = '✓ Started';
                    // Start polling immediately so the banner appears
                    if (!pollTimer) pollTimer = setInterval(checkStatus, 8000);
                    checkStatus();
                } else {
                    alert(data.error || 'Could not start the run.');
                    ttbRunBtn.disabled = false;
                    ttbRunBtn.textContent = '▶ Run Now';
                }
            } catch {
                ttbRunBtn.disabled = false;
                ttbRunBtn.textContent = '▶ Run Now';
            }
        });
    }

    // ── Stop button (superadmin only) ──────────────────────────────────────
    if (isSuperadmin) {
        trbStopBtn.classList.remove('hidden');
        trbStopBtn.addEventListener('click', async () => {
            if (!confirm('Stop the current TAiQ scrape? Tenders found so far will be saved.')) return;
            trbStopBtn.disabled = true;
            trbStopBtn.textContent = '⏳ Stopping…';
            try {
                const res = await authFetch('/taiq/stop', { method: 'POST' });
                if (!res) return;
                const data = await res.json();
                if (data.ok) {
                    trbStopBtn.textContent = '✓ Stop sent';
                    trbProgressTxt.textContent = 'Stop signal sent — finishing current tender…';
                } else {
                    trbStopBtn.textContent = '⏹ Stop';
                    trbStopBtn.disabled = false;
                    alert(data.error || 'Could not stop the run.');
                }
            } catch {
                trbStopBtn.textContent = '⏹ Stop';
                trbStopBtn.disabled = false;
            }
        });
    }

    // ── Bootstrap ──────────────────────────────────────────────────────────
    loadHistory();
    checkStatus();

    // ── History + calendar ─────────────────────────────────────────────────

    async function loadHistory() {
        const res = await authFetch('/taiq/history');
        if (!res) return;
        const data = await res.json();
        dateStatuses = {};
        (data.dates || []).forEach(d => { dateStatuses[d.date] = d.status; });
        renderCalendar();
    }

    function renderCalendar() {
        const MONTHS = ['January','February','March','April','May','June',
                        'July','August','September','October','November','December'];
        calLabel.textContent = `${MONTHS[calMonth]} ${calYear}`;

        const firstDay    = new Date(calYear, calMonth, 1).getDay();
        const daysInMonth = new Date(calYear, calMonth + 1, 0).getDate();
        const todayStr    = _fmtDate(today);
        let html = '';

        for (let i = 0; i < firstDay; i++) html += '<div class="taiq-cal-day taiq-cal-empty"></div>';

        for (let d = 1; d <= daysInMonth; d++) {
            const ds = `${calYear}-${String(calMonth+1).padStart(2,'0')}-${String(d).padStart(2,'0')}`;
            const status   = dateStatuses[ds];
            const isToday  = ds === todayStr;
            const isSel    = ds === selectedDate;
            const isFuture = ds > todayStr;
            let cls = 'taiq-cal-day';
            if (isToday)  cls += ' taiq-cal-today';
            if (isSel)    cls += ' taiq-cal-selected';
            if (isFuture) cls += ' taiq-cal-future';
            if (status)   cls += ` taiq-cal-has-data`;

            const dot = status
                ? `<span class="taiq-cal-dot dot-${status}"></span>`
                : '';
            html += `<div class="${cls}" data-date="${ds}">${d}${dot}</div>`;
        }
        calGrid.innerHTML = html;

        calGrid.querySelectorAll('.taiq-cal-day:not(.taiq-cal-empty):not(.taiq-cal-future)').forEach(el => {
            el.addEventListener('click', () => {
                if (!dateStatuses[el.dataset.date]) return;
                selectedDate = el.dataset.date;
                renderCalendar();
                loadDateData(selectedDate);
            });
        });
    }

    // ── Status check (running banner) ──────────────────────────────────────

    async function checkStatus() {
        const res = await authFetch('/taiq/status');
        if (!res) return;
        const data = await res.json();
        const run  = data.run;

        if (run && run.status === 'running') {
            showRunningBanner(run);
            if (isSuperadmin) { ttbRunBtn.disabled = true; ttbRunBtn.textContent = '▶ Run Now'; }
            if (!pollTimer) pollTimer = setInterval(checkStatus, 8000);
            // Start live log poll only when run id changes (avoids restart on every 8s tick)
            if (canSeeLogs && lastLogRunId !== run.id) _startLogPoll(run.id);
        } else {
            runningBanner.classList.add('hidden');
            if (isSuperadmin) { ttbRunBtn.disabled = false; ttbRunBtn.textContent = '▶ Run Now'; }
            if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
            _stopLogPoll();
            // Refresh calendar when a run just finished (any terminal status)
            if (run && ['complete', 'failed', 'stopped'].includes(run.status)) {
                loadHistory();
                if (selectedDate === run.run_date) loadDateData(selectedDate);
            }
        }
    }

    function showRunningBanner(run) {
        runningBanner.classList.remove('hidden');
        const done  = run.keywords_done || 0;
        const total = run.total_keywords || '?';
        trbKwNum.textContent = `${done} / ${total}`;
        trbTdNum.textContent = run.total_tenders || 0;

        if (run.stop_requested) {
            trbProgressTxt.textContent = 'Stop signal sent — finishing current tender…';
            if (isSuperadmin) { trbStopBtn.textContent = '✓ Stop sent'; trbStopBtn.disabled = true; }
        } else {
            const curKw = run.current_keyword
                ? ` · "${run.current_keyword}"`
                : '';
            trbProgressTxt.textContent =
                `Scanning all sites — ${done} of ${total} keyword/site combinations done, `
                + `${run.total_tenders || 0} tenders found${curKw}`;
            if (isSuperadmin) { trbStopBtn.textContent = '⏹ Stop'; trbStopBtn.disabled = false; }
        }
    }

    // ── Date data loading ──────────────────────────────────────────────────

    async function loadDateData(dateStr) {
        emptyState.classList.add('hidden');
        runSummary.classList.remove('hidden');
        filterRow.classList.remove('hidden');
        runSummary.querySelector('#trs-date').textContent = _pretty(dateStr);
        tendersGrid.innerHTML = '<p class="empty-msg">Loading…</p>';

        const res = await authFetch(`/taiq/date/${dateStr}`);
        if (!res) return;
        const data = await res.json();

        if (!data.run) {
            runSummary.classList.add('hidden');
            filterRow.classList.add('hidden');
            document.getElementById('taiq-report-card')?.classList.add('hidden');
            tendersGrid.innerHTML = '<p class="empty-msg">No run data found for this date.</p>';
            return;
        }

        renderRunSummary(data.run);
        renderRunReport(data.run, data.site_names || {});
        currentRunId = data.run.id;
        allTenders   = data.tenders || [];
        applyFilter();
        if (canSeeLogs) loadLogs(data.run.id);
    }

    function renderRunSummary(run) {
        const badgeEl = document.getElementById('trs-status-badge');
        badgeEl.textContent = run.status.charAt(0).toUpperCase() + run.status.slice(1);
        badgeEl.className   = 'status-badge';
        if (run.status === 'complete')      badgeEl.classList.add('success');
        else if (run.status === 'failed')   badgeEl.classList.add('danger');
        else if (run.status === 'stopped')  badgeEl.classList.add('stopped');
        else if (run.status === 'running')  badgeEl.classList.add('pulse');

        document.getElementById('trs-kw-done').textContent =
            `${run.keywords_done || 0} / ${run.total_keywords || 0}`;
        document.getElementById('trs-tenders').textContent = run.total_tenders || 0;
        document.getElementById('trs-duration').textContent = _duration(run.started_at, run.finished_at);

        const errEl = document.getElementById('trs-error');
        if (run.error_msg) {
            errEl.textContent = run.error_msg;
            errEl.classList.remove('hidden');
        } else {
            errEl.classList.add('hidden');
        }
    }

    // ── Per-run report card ────────────────────────────────────────────────

    // Why results were filtered — tile order follows the counts, not this list.
    // "problem" reasons are things to fix; the rest is normal filtering.
    const REASON_META = {
        title_miss: { label: 'Keyword not in title',        icon: '🔤', kind: 'normal'  },
        stale:      { label: 'Older than 24 hours',         icon: '📅', kind: 'normal'  },
        closed:     { label: 'Archived or expired',         icon: '🗄️', kind: 'normal'  },
        duplicate:  { label: 'Already collected',           icon: '🔁', kind: 'normal'  },
        negative:   { label: 'Blocked by negative keyword', icon: '🚫', kind: 'normal'  },
        no_date:    { label: 'No publish date found',       icon: '❔', kind: 'problem' },
        error:      { label: 'Errored while scraping',      icon: '⚠️', kind: 'problem' },
    };

    // Segments of each website's "where its results went" bar. This ORDER is
    // what keeps neighbouring colours tellable apart for colour-blind readers
    // (validated adjacent pairs) — don't reorder or recolour one segment alone.
    const SEGMENTS = [
        { key: 'saved',   label: 'Saved',                from: null },
        { key: 'title',   label: 'Keyword not in title', from: ['title_miss'] },
        { key: 'old',     label: 'Old or closed',        from: ['stale', 'closed'] },
        { key: 'dup',     label: 'Already collected',    from: ['duplicate'] },
        { key: 'neg',     label: 'Negative keyword',     from: ['negative'] },
        { key: 'problem', label: 'Errors / no date',     from: ['error', 'no_date'] },
    ];

    const SITE_FILTERS = [
        { key: 'all',    label: 'All websites', test: () => true },
        { key: 'saved',  label: 'Saved tenders', test: s => s.saved > 0 },
        { key: 'errors', label: 'Had errors',   test: s => (s.rejected?.error || 0) > 0 },
        { key: 'empty',  label: 'No results',   test: s => s.listed === 0 },
    ];

    // Website-breakdown view state; survives re-renders of the grid only.
    const rr = { sites: [], names: {}, filter: 'all', query: '', sort: 'run' };

    const _num = v => Number(v || 0).toLocaleString('en-IN');
    const _esc = s => String(s ?? '').replace(/[&<>"']/g,
        c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
    function _pct(n, of) {
        if (!of || !n) return '0%';
        const p = n / of * 100;
        if (p < 0.1) return '<0.1%';
        if (n < of && p >= 99.95) return '>99.9%';
        // One decimal where rounding would mislead: small shares, and shares
        // close to — but not — the whole (99.8% must not read as 100%).
        return `${p < 10 || (n < of && p > 99) ? p.toFixed(1) : Math.round(p)}%`;
    }

    // One delegated listener: the card's HTML is replaced on every date pick.
    const reportCard = document.getElementById('taiq-report-card');
    if (reportCard) {
        reportCard.addEventListener('input', e => {
            if (e.target.matches('[data-rr="query"]')) { rr.query = e.target.value; _renderSiteGrid(); }
        });
        reportCard.addEventListener('change', e => {
            if (e.target.matches('[data-rr="sort"]')) { rr.sort = e.target.value; _renderSiteGrid(); }
        });
        reportCard.addEventListener('click', e => {
            const chip = e.target.closest('[data-rr-filter]');
            if (!chip) return;
            rr.filter = chip.dataset.rrFilter;
            reportCard.querySelectorAll('[data-rr-filter]').forEach(c =>
                c.setAttribute('aria-pressed', String(c.dataset.rrFilter === rr.filter)));
            _renderSiteGrid();
        });
    }

    function renderRunReport(run, siteNames) {
        const card = reportCard;
        if (!card) return;
        let stats = null;
        try {
            stats = typeof run.stats_json === 'string'
                ? JSON.parse(run.stats_json) : run.stats_json;
        } catch { /* pre-report-card runs have no stats */ }

        if (!stats || !stats.totals || run.status === 'running') {
            card.classList.add('hidden');
            card.innerHTML = '';
            return;
        }

        const t = stats.totals;
        rr.names = siteNames || {};
        rr.sites = Object.entries(stats.sites || {}).map(([key, s], i) => ({ key, order: i, ...s }));

        // ── Headline tiles ──
        const kpis = `
            <div class="rr-kpis">
                <div class="rr-kpi">
                    <span class="rr-kpi-label">Sites scanned</span>
                    <span class="rr-kpi-num">${_num(t.sites_scanned)}</span>
                    <span class="rr-kpi-sub">${_num(run.keywords_done || t.keywords_done)} keyword searches</span>
                </div>
                <div class="rr-kpi">
                    <span class="rr-kpi-label">Results looked at</span>
                    <span class="rr-kpi-num">${_num(t.listed)}</span>
                    <span class="rr-kpi-sub">across all websites</span>
                </div>
                <div class="rr-kpi rr-kpi-saved">
                    <span class="rr-kpi-label">✓ Tenders saved</span>
                    <span class="rr-kpi-num">${_num(t.saved)}</span>
                    <span class="rr-kpi-sub">${t.saved
                        ? (t.ai_matched ? `incl. ✨ ${_num(t.ai_matched)} AI match${t.ai_matched > 1 ? 'es' : ''}` : 'ready for review below')
                        : 'nothing new this run'}</span>
                </div>
                <div class="rr-kpi">
                    <span class="rr-kpi-label">Filtered out</span>
                    <span class="rr-kpi-num">${_num(t.rejected_total)}</span>
                    <span class="rr-kpi-sub">${_pct(t.rejected_total, t.listed)} of results</span>
                </div>
            </div>`;

        // ── Why they were filtered ──
        const reasonTiles = Object.entries(t.rejected || {})
            .filter(([, n]) => n > 0)
            .sort((a, b) => b[1] - a[1])
            .map(([k, n]) => {
                const m = REASON_META[k] || { label: k, icon: '•', kind: 'normal' };
                const share = t.rejected_total ? n / t.rejected_total * 100 : 0;
                return `
                <div class="rr-reason rr-reason-${m.kind}">
                    <span class="rr-reason-icon" aria-hidden="true">${m.icon}</span>
                    <div class="rr-reason-body">
                        <div class="rr-reason-top">
                            <span class="rr-reason-num">${_num(n)}</span>
                            <span class="rr-reason-share">${_pct(n, t.rejected_total)}</span>
                        </div>
                        <span class="rr-reason-label">${_esc(m.label)}</span>
                        <div class="rr-meter" aria-hidden="true"><span style="width:${Math.max(share, 1.5)}%"></span></div>
                    </div>
                </div>`;
            }).join('');

        // ── Website breakdown (controls + grid; grid re-renders on its own) ──
        const chips = SITE_FILTERS.map(f => {
            const n = rr.sites.filter(f.test).length;
            return `<button type="button" class="rr-chip rr-chip-${f.key}" data-rr-filter="${f.key}"
                        aria-pressed="${f.key === rr.filter}">${f.label} <span>${n}</span></button>`;
        }).join('');
        const legend = SEGMENTS.map(sg =>
            `<span class="rr-legend-item"><i class="rr-sw rr-seg-${sg.key}"></i>${sg.label}</span>`).join('');

        card.innerHTML = `
            <div class="rr-head">
                <div class="rr-title">📋 Run Report</div>
                <span class="rr-head-sub">What the run looked at, and why results were kept or filtered</span>
            </div>
            ${kpis}
            ${reasonTiles ? `
            <section class="rr-section">
                <h3 class="rr-h3">Why they were filtered</h3>
                <div class="rr-reasons">${reasonTiles}</div>
            </section>` : ''}
            <section class="rr-section">
                <div class="rr-sites-head">
                    <h3 class="rr-h3">Website breakdown</h3>
                    <div class="rr-controls">
                        <input type="search" class="rr-search" data-rr="query" placeholder="Search websites…"
                               value="${_esc(rr.query)}" aria-label="Search websites">
                        <select class="rr-sort" data-rr="sort" aria-label="Sort websites">
                            <option value="run"${rr.sort === 'run' ? ' selected' : ''}>Run order</option>
                            <option value="listed"${rr.sort === 'listed' ? ' selected' : ''}>Most results</option>
                            <option value="saved"${rr.sort === 'saved' ? ' selected' : ''}>Most saved</option>
                            <option value="name"${rr.sort === 'name' ? ' selected' : ''}>Name A–Z</option>
                        </select>
                    </div>
                </div>
                <div class="rr-chips" role="group" aria-label="Show websites">${chips}</div>
                <div class="rr-legend">${legend}</div>
                <div class="rr-site-grid" id="rr-site-grid"></div>
            </section>
        `;
        _renderSiteGrid();
        card.classList.remove('hidden');
    }

    function _siteLabel(key) {
        return rr.names[key] || key.toUpperCase();
    }

    function _renderSiteGrid() {
        const grid = document.getElementById('rr-site-grid');
        if (!grid) return;
        const filter = SITE_FILTERS.find(f => f.key === rr.filter) || SITE_FILTERS[0];
        const q = rr.query.trim().toLowerCase();

        let sites = rr.sites.filter(filter.test).filter(s =>
            !q || s.key.includes(q) || _siteLabel(s.key).toLowerCase().includes(q));
        const by = {
            run:    (a, b) => a.order - b.order,
            listed: (a, b) => b.listed - a.listed || a.order - b.order,
            saved:  (a, b) => b.saved - a.saved || b.listed - a.listed,
            name:   (a, b) => a.key.localeCompare(b.key),
        }[rr.sort] || ((a, b) => a.order - b.order);
        sites = sites.sort(by);

        grid.innerHTML = sites.length
            ? sites.map(_siteCard).join('')
            : (rr.sites.length
                ? '<p class="rr-empty">No websites match this filter.</p>'
                : '<p class="rr-empty">No per-site details recorded for this run.</p>');
    }

    function _siteCard(s) {
        const rej    = s.rejected || {};
        const errors = rej.error || 0;
        const state  = s.saved > 0 ? 'saved'
                     : s.listed === 0 ? 'empty'
                     : errors > 0 ? 'error' : 'filtered';

        const pills = [];
        if (s.saved > 0)  pills.push(`<span class="rr-pill rr-pill-saved">✓ ${_num(s.saved)} saved</span>`);
        if (s.ai_matched > 0) pills.push(`<span class="rr-pill rr-pill-ai" title="Title lacked the keyword; the AI confirmed the scope">✨ ${_num(s.ai_matched)} AI match${s.ai_matched > 1 ? 'es' : ''}</span>`);
        if (errors > 0)   pills.push(`<span class="rr-pill rr-pill-error">⚠ ${_num(errors)} error${errors > 1 ? 's' : ''}</span>`);
        if (state === 'empty')    pills.push('<span class="rr-pill rr-pill-empty">○ No results</span>');
        if (state === 'filtered') pills.push('<span class="rr-pill rr-pill-filtered">Nothing new</span>');

        const segVals = SEGMENTS.map(sg => ({
            ...sg,
            n: sg.from ? sg.from.reduce((acc, k) => acc + (rej[k] || 0), 0) : s.saved,
        }));
        const total = segVals.reduce((acc, sg) => acc + sg.n, 0);

        const bar = total
            ? `<div class="rr-bar" role="img" aria-label="${_esc(
                    segVals.filter(sg => sg.n).map(sg => `${sg.label}: ${sg.n}`).join(', '))}">
                ${segVals.filter(sg => sg.n).map(sg =>
                    `<span class="rr-seg rr-seg-${sg.key}" style="flex-grow:${sg.n}"
                           title="${_esc(sg.label)}: ${_num(sg.n)} (${_pct(sg.n, total)})"></span>`).join('')}
               </div>`
            : '<div class="rr-bar rr-bar-empty" aria-hidden="true"></div>';

        const why = total
            ? `<ul class="rr-why">${segVals.filter(sg => sg.n).sort((a, b) => b.n - a.n).slice(0, 3).map(sg =>
                    `<li><i class="rr-sw rr-seg-${sg.key}"></i><span>${sg.label}</span><b>${_num(sg.n)}</b></li>`).join('')}</ul>`
            : `<p class="rr-note">${s.keywords_done
                    ? `No results for any of its ${_num(s.keywords_done)} keyword searches.`
                    : 'No results this run.'}</p>`;

        const key   = s.key;
        const label = _siteLabel(key);
        const initials = key.replace(/[^a-z0-9]/gi, '').slice(0, 2).toUpperCase();

        return `
            <article class="rr-site rr-site-${state}">
                <header class="rr-site-head">
                    <span class="rr-avatar" aria-hidden="true">${_esc(initials)}</span>
                    <div class="rr-site-name">
                        <strong>${_esc(key.toUpperCase())}</strong>
                        <span title="${_esc(label)}">${_esc(label)}</span>
                    </div>
                </header>
                <div class="rr-pills">${pills.join('')}</div>
                <div class="rr-site-nums">
                    <div><b>${_num(s.listed)}</b><span>looked at</span></div>
                    <div class="rr-site-saved"><b>${_num(s.saved)}</b><span>saved</span></div>
                    <div><b>${_num(s.rejected_total)}</b><span>filtered</span></div>
                </div>
                ${bar}
                ${why}
            </article>`;
    }

    function applyFilter() {
        const kw = filterKw.value.trim().toLowerCase();
        const filtered = kw
            ? allTenders.filter(t =>
                (t.keyword || '').toLowerCase().includes(kw) ||
                (t.title || '').toLowerCase().includes(kw))
            : allTenders;
        countLbl.textContent = `${filtered.length} tender${filtered.length !== 1 ? 's' : ''}`;
        if (filtered.length === 0) {
            tendersGrid.innerHTML = '<p class="empty-msg">No tenders match your filter.</p>';
        } else {
            tendersGrid.innerHTML = filtered.map(t => _tenderCard(t)).join('');
        }
    }

    // ── Logs panel ─────────────────────────────────────────────────────────

    function _startLogPoll(runId) {
        if (!canSeeLogs) return;
        _stopLogPoll();
        lastLogRunId = runId;
        loadLogs(runId, true);
        logPollTimer = setInterval(() => loadLogs(runId, true), 3000);
    }

    function _stopLogPoll() {
        if (logPollTimer) { clearInterval(logPollTimer); logPollTimer = null; }
        logsLiveBadge.classList.add('hidden');
    }

    async function loadLogs(runId, isLive = false) {
        if (!canSeeLogs) return;
        const url = runId != null ? `/taiq/logs?run_id=${runId}` : '/taiq/logs';
        const res = await authFetch(url);
        if (!res) return;
        const data = await res.json();
        if (!data || !Array.isArray(data.lines)) return;

        const atBottom = logsLines.scrollHeight - logsLines.scrollTop
                         <= logsLines.clientHeight + 40;

        logsLines.innerHTML = data.lines.length
            ? data.lines.map(_formatLogLine).join('\n')
            : '<span class="log-muted">No log entries yet.</span>';

        if (data.live) {
            logsLiveBadge.classList.remove('hidden');
        } else {
            logsLiveBadge.classList.add('hidden');
        }

        // Auto-scroll to bottom if user was already at the bottom
        if (atBottom || isLive) {
            logsLines.scrollTop = logsLines.scrollHeight;
        }
    }

    function _formatLogLine(line) {
        const esc = line.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
        let cls = '';
        if (/✅|complete|✓ Saved/.test(line))                         cls = 'log-success';
        else if (/❌|FAILED|Error|error/.test(line))                   cls = 'log-error';
        else if (/⚠️|Skipping|No publication date/.test(line))        cls = 'log-warn';
        else if (/⏩ Duplicate|📅 Skipping/.test(line))               cls = 'log-skip';
        else if (/▶️ Keyword:|▶️ Processing/.test(line))              cls = 'log-keyword';
        else if (/📊 Summaris|→ Summaris/.test(line))                 cls = 'log-info';
        else if (/⏹ Stop|stopped/.test(line))                         cls = 'log-stop';
        return cls ? `<span class="${cls}">${esc}</span>` : esc;
    }

    // ── File download helpers ──────────────────────────────────────────────

    tendersGrid.addEventListener('click', e => {
        const btn = e.target.closest('.card-files-btn');
        if (btn) _toggleCardFiles(btn);
    });

    async function _toggleCardFiles(btn) {
        const card = btn.closest('.result-card');
        let list = card.querySelector('.card-files-list');
        if (list) {
            const hidden = list.style.display === 'none';
            list.style.display = hidden ? '' : 'none';
            btn.textContent = hidden ? '📎 Hide files' : '📎 Files';
            return;
        }
        btn.textContent = 'Loading…';
        btn.disabled = true;
        try {
            const token = getToken() || '';
            const dir   = btn.dataset.dir;
            const res   = await fetch(`/tender/files?dir=${encodeURIComponent(dir)}&token=${encodeURIComponent(token)}`);
            const files = await res.json();
            if (!Array.isArray(files) || files.length === 0) {
                btn.textContent = '📎 No files';
                btn.disabled = false;
                return;
            }
            list = document.createElement('div');
            list.className = 'card-files-list';
            list.innerHTML = files.map(f => {
                const url = `/download/file?path=${encodeURIComponent(f.path)}&token=${encodeURIComponent(getToken() || '')}`;
                return `<div class="card-file-item">
                    <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/></svg>
                    <a href="${url}" download title="${f.name}">${f.name}</a>
                </div>`;
            }).join('');
            card.appendChild(list);
            btn.textContent = '📎 Hide files';
            btn.disabled = false;
        } catch (_) {
            btn.textContent = '📎 Error';
            btn.disabled = false;
        }
    }

    // ── Card renderer ──────────────────────────────────────────────────────

    function _tenderCard(t) {
        const fields    = t.fields || {};
        const fieldRows = Object.entries(fields).slice(0, 3).map(([k, v]) => {
            const val = String(v).length > 55 ? String(v).substring(0, 55) + '…' : String(v);
            return `<div class="card-field"><strong>${k}</strong><span>${val}</span></div>`;
        }).join('');

        // An undecided job posting shows as its own state, not as review
        // backlog — see the Status page for the same rule.
        const isJob    = (t.review_status || 'pending') === 'pending' && t.tender_type === 'job';
        const rvStatus = isJob ? 'job' : (t.review_status || 'pending');
        const rvIcon   = rvStatus === 'approved' ? '✅'
                       : rvStatus === 'rejected' ? '❌'
                       : rvStatus === 'job'      ? '💼' : '⏳';
        const rvLabel  = rvStatus === 'job' ? 'job tender' : rvStatus;
        const rvChip   = `<span class="card-review-chip chip-${rvStatus}">${rvIcon} ${rvLabel}</span>`;

        let actionsHtml = '<div class="card-actions">';
        if (t.url) {
            actionsHtml += `<a href="${t.url}" target="_blank" class="card-link">View ↗</a>`;
        }
        if (t.tender_dir) {
            const dlUrl = `/download/tender?path=${encodeURIComponent(t.tender_dir)}&token=${encodeURIComponent(getToken() || '')}`;
            actionsHtml += `<a href="${dlUrl}" class="card-dl-btn" download>⬇ Download All</a>`;
            actionsHtml += `<button class="card-files-btn" data-dir="${t.tender_dir}">📎 Files</button>`;
        }
        actionsHtml += `<a href="/status?open=taiq:${t.id}" class="card-review-link">📝 Review</a>`;
        actionsHtml += '</div>';

        return `
            <div class="result-card">
                <div class="card-meta">
                    <span class="site-badge site-${t.site}">${(t.site || '').toUpperCase()}</span>
                    <span class="kw-tag">${t.keyword || ''}</span>
                    ${t.ai_match ? `<span class="ai-chip" title="AI match — ${_esc(t.ai_match)}">✨ AI match</span>` : ''}
                    ${rvChip}
                </div>
                <h4>${t.title || 'Unknown Opportunity'}</h4>
                <div class="card-fields">${fieldRows}</div>
                ${actionsHtml}
            </div>
        `;
    }

    // ── Utility ────────────────────────────────────────────────────────────

    function _fmtDate(d) {
        return `${d.getFullYear()}-${String(d.getMonth()+1).padStart(2,'0')}-${String(d.getDate()).padStart(2,'0')}`;
    }

    function _pretty(ds) {
        if (!ds) return '—';
        const [y, m, d] = ds.split('-');
        const months = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
        return `${parseInt(d)} ${months[parseInt(m)-1]} ${y}`;
    }

    function _duration(start, end) {
        if (!start || !end) return '—';
        try {
            const ms = new Date(end) - new Date(start);
            if (ms < 0) return '—';
            const h = Math.floor(ms / 3600000);
            const m = Math.floor((ms % 3600000) / 60000);
            if (h > 0) return `${h}h ${m}m`;
            return `${m}m`;
        } catch { return '—'; }
    }
});
