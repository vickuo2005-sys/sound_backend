(() => {
    const view = document.getElementById('view-gateway-test');
    if (!view) return;
    const form = document.getElementById('gatewayTestForm');
    const input = document.getElementById('gatewayTestToken');
    const submit = document.getElementById('gatewayTestSubmit');
    const signOut = document.getElementById('gatewayTestClear');
    const status = document.getElementById('gatewayTestStatus');
    const data = document.getElementById('gatewayTestData');
    const nodes = document.getElementById('gatewayTestNodes');
    const events = document.getElementById('gatewayTestEvents');
    const stamp = new Intl.DateTimeFormat('zh-TW', {dateStyle: 'short', timeStyle: 'medium'});

    let token = '';
    let activeRequest = null;

    function date(value) {
        return value == null ? '—' : stamp.format(value);
    }

    function cells(values) {
        const row = document.createElement('tr');
        for (const value of values) {
            const cell = document.createElement('td');
            cell.textContent = value ?? '—';
            row.append(cell);
        }
        return row;
    }

    function rows(target, entries, makeRow, emptyLabel, columns) {
        if (entries.length) {
            target.replaceChildren(...entries.map(makeRow));
            return;
        }
        const row = cells([emptyLabel]);
        row.firstChild.colSpan = columns;
        row.firstChild.className = 'table-empty';
        target.replaceChildren(row);
    }

    function reset(message) {
        token = '';
        activeRequest?.abort();
        activeRequest = null;
        input.value = '';
        input.disabled = false;
        submit.disabled = false;
        signOut.hidden = true;
        status.textContent = message;
        data.hidden = true;
        nodes.replaceChildren();
        events.replaceChildren();
    }

    async function refresh() {
        if (!token || activeRequest || document.hidden || !view.classList.contains('active')) return;
        const request = new AbortController();
        activeRequest = request;
        const timeout = setTimeout(() => request.abort(), 8000);
        try {
            const response = await fetch('/api/gateway-dashboard/reports', {
                cache: 'no-store', redirect: 'error', signal: request.signal,
                headers: {'x-gateway-dashboard-read-token': token},
            });
            if (activeRequest !== request) return;
            if (response.status === 401) {
                reset('檢視 Token 無效，請重新輸入。');
                input.focus();
                return;
            }
            if (!response.ok) throw new Error('Gateway feed unavailable');
            const snapshot = await response.json();
            if (activeRequest !== request) return;
            rows(nodes, snapshot.nodes, row => cells([
                row.device_id, row.gateway_id, date(row.timestamp_ms), `${row.battery}%`,
            ]), '等待節點回報', 4);
            rows(events, snapshot.events, row => cells([
                row.device_id, date(row.event_time_ms), row.label,
                row.confidence == null ? null : `${(row.confidence * 100).toFixed(1)}%`,
                row.event_id,
            ]), '尚無偵測事件', 5);
            data.hidden = false;
            status.textContent = '最近 ' + snapshot.total_reports + ' 筆回報 · ' + snapshot.nodes.length + ' 個節點';
        } catch (_) {
            if (activeRequest === request) status.textContent = '暫時無法讀取 Gateway 回報，稍後重試。';
        } finally {
            clearTimeout(timeout);
            if (activeRequest === request) {
                activeRequest = null;
                submit.disabled = false;
            }
        }
    }

    form.addEventListener('submit', event => {
        event.preventDefault();
        token = input.value.trim();
        if (!token) return;
        input.value = '';
        status.textContent = '讀取測試回報中…';
        submit.disabled = true;
        signOut.hidden = false;
        void refresh();
    });

    signOut.addEventListener('click', () => {
        reset('輸入檢視 Token 以載入測試資料。');
        input.focus();
    });
    const tab = document.querySelector('[data-view-target="gateway-test"]');
    tab?.addEventListener('click', refresh);
    if (window.location.pathname === '/dashboard/gateway-test') tab?.click();
    setInterval(refresh, 5000);
})();
