(() => {
    const section = document.getElementById('gatewayOverview');
    if (!section) return;
    const overview = document.getElementById('view-dashboard');
    const status = document.getElementById('gatewayOverviewStatus');
    const nodes = document.getElementById('gatewayOverviewNodes');
    const events = document.getElementById('gatewayOverviewEvents');
    const formatTime = new Intl.DateTimeFormat('zh-TW', {
        dateStyle: 'short',
        timeStyle: 'medium',
    });
    let inFlight = false;
    let hasSnapshot = false;

    function row(title, timestamp, detail, recent) {
        const item = document.createElement('li');
        const identity = document.createElement('span');
        const label = document.createElement('strong');
        label.textContent = title;
        const time = document.createElement('time');
        time.dateTime = new Date(timestamp).toISOString();
        time.textContent = formatTime.format(timestamp);
        identity.append(label, time);
        const description = document.createElement('span');
        description.className = 'gateway-overview-detail';
        description.textContent = detail;
        if (recent !== undefined) description.dataset.recent = String(recent);
        item.append(identity, description);
        return item;
    }

    function renderList(list, entries, emptyText) {
        if (entries.length) {
            list.replaceChildren(...entries);
            return;
        }
        const empty = document.createElement('li');
        empty.className = 'muted';
        empty.textContent = emptyText;
        list.replaceChildren(empty);
    }

    async function refresh() {
        if (inFlight || document.hidden || !overview.classList.contains('active')) return;
        inFlight = true;
        const controller = new AbortController();
        const timeout = setTimeout(() => controller.abort(), 7000);
        try {
            const response = await fetch('/api/gateway-dashboard/overview', {
                cache: 'no-store',
                redirect: 'error',
                signal: controller.signal,
            });
            if (!response.ok) throw new Error('Gateway overview unavailable');
            const snapshot = await response.json();
            const recent = snapshot.nodes.filter(node => node.recent).length;
            renderList(nodes, snapshot.nodes.map(node => row(
                node.device_id, node.timestamp_ms,
                node.recent ? '近期有回報' : '等待新回報', node.recent,
            )), '等待節點回報');
            renderList(events, snapshot.events.map(event => row(
                event.device_id, event.event_time_ms,
                event.confidence == null ? event.label : event.label + ' · ' + (100 * event.confidence).toFixed(1) + '%',
            )), '尚無偵測事件');
            const nextStatus = snapshot.nodes.length
                ? recent + ' / ' + snapshot.nodes.length + ' 個節點近期有回報'
                : '等待 Gateway 傳入資料';
            if (status.textContent !== nextStatus) status.textContent = nextStatus;
            hasSnapshot = true;
        } catch (_) {
            const nextStatus = hasSnapshot ? '更新暫停，保留上次讀取的回報。' : '暫時無法讀取 Gateway 回報。';
            if (status.textContent !== nextStatus) status.textContent = nextStatus;
        } finally {
            clearTimeout(timeout);
            inFlight = false;
        }
    }

    document.querySelector('.nav-button[data-view-target="dashboard"]')?.addEventListener('click', refresh);
    document.addEventListener('visibilitychange', refresh);
    void refresh();
    setInterval(refresh, 5000);
})();
