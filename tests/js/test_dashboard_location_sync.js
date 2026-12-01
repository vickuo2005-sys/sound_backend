const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const html = fs.readFileSync(path.join(__dirname, '../../templates/dashboard_v2_4.html'), 'utf8');

// Exercise the actual template functions, including the API and WebSocket entry points.
// A missing/renamed function fails this extraction instead of testing a copied implementation.
function include(context, name) {
    const declaration = new RegExp(`^ {8}(?:async )?function ${name}\\(`, 'm');
    const start = html.search(declaration);
    assert(start >= 0, `Template function ${name} must exist`);
    const rest = html.slice(start + 1);
    const next = rest.search(/^ {8}(?:async )?function /m);
    assert(next >= 0, `Template function ${name} must have a following declaration`);
    vm.runInContext(html.slice(start, start + 1 + next), context, {filename: `template:${name}`});
}

const fixed = {device_id: 'node_A01', latitude: 25, longitude: 121, accuracy_m: 4};
const oldDevice = {
    device_id: 'node_A01', status: 'offline', fixed_latitude: 25, fixed_longitude: 121,
    marker_latitude: 25, marker_longitude: 121, effective_latitude: 25, effective_longitude: 121,
};
const clearedDevice = {
    device_id: 'node_A01', status: 'online', fixed_latitude: null, fixed_longitude: null,
    fixed_location_accuracy_m: null, marker_latitude: 26, marker_longitude: 122,
    effective_latitude: 26, effective_longitude: 122, effective_location_source: 'gps',
};

function harness(deleteDevice = null) {
    const pending = [];
    const writes = [];
    const toasts = [];
    const state = {
        locationsVersion: 0, snapshotInFlight: false, loaded: false, devicesAt: 0,
        devices: new Map([['node_A01', {...oldDevice}], ['node_A02', {device_id: 'node_A02'}]]),
        fixedLocations: new Map([['node_A01', {...fixed}]]),
        events: [], tracks: new Map(), groups: new Map(),
        locationEditDeviceId: 'node_A01', locationClearArmed: true,
    };
    const context = vm.createContext({
        state, Date, deviceSnapshotPollInFlight: false, locationTokenRequired: false,
        normalizeEvent: event => event, eventTime: event => Date.parse(event.timestamp),
        trackId: track => String(track.id), groupId: group => String(group.id),
        fetchJson: url => new Promise((resolve, reject) => pending.push({url, resolve, reject})),
        fetch: async (url, options) => {
            writes.push({url, options});
            return {ok: true, json: async () => ({status: 'success', device_id: 'node_A01', deleted: true, device: deleteDevice})};
        },
        locationRequestHeaders: () => ({'Content-Type': 'application/json'}),
        setLocationBusy: busy => {state.locationBusy = busy;},
        closeLocationEditor: () => {state.locationEditDeviceId = null;},
        shortNodeId: value => value,
        showToast: value => toasts.push(value),
        renderAll: () => {}, renderMetrics: () => {}, renderNodeStatus: () => {},
        renderNodesView: () => {}, renderHealth: () => {}, renderMap: () => {},
        renderCommandBar: () => {}, renderOverview: () => {},
        refreshMissedEvents: () => {},
    });
    ['finite', 'upsertDevice', 'updateFixedLocationCache', 'refreshSnapshot', 'refreshDeviceSnapshot',
        'clearFixedLocation', 'removeNodeFromDashboard', 'handleWebSocketMessage'].forEach(name => include(context, name));
    return {context, state, pending, writes, toasts};
}

function responseFor(url, devices = [oldDevice], locations = [fixed]) {
    if (url === '/device-status') return {devices};
    if (url === '/device-locations') return {status: 'success', device_locations: locations};
    if (url.startsWith('/events?')) return {events: []};
    if (url.startsWith('/tracks?')) return {tracks: []};
    if (url.startsWith('/event-groups?')) return {event_groups: []};
    if (url === '/health') return {status: 'ok'};
    if (url === '/runtime-status') return {app_env: 'staging'};
    throw new Error(`Unexpected read ${url}`);
}

function assertCleared(h, hasStatus) {
    assert.equal(h.state.fixedLocations.has('node_A01'), false, 'Fixed configuration must stay removed');
    assert.equal(h.state.devices.has('node_A01'), hasStatus, 'Configuration-only nodes must disappear; reported devices remain');
    if (hasStatus) {
        const current = h.state.devices.get('node_A01');
        assert.equal(current.fixed_latitude, null, 'Cleared fixed fields must not be restored');
        assert.equal(current.marker_latitude, 26, 'The reported GPS marker must survive the old snapshot');
        assert.equal(current.effective_longitude, 122);
    }
}

function verifyLocalOfflineNodeHiding() {
    const firstReport = '2026-11-28T00:00:00Z';
    const offline = {...oldDevice, last_seen: firstReport};
    const other = {device_id: 'node_A02', status: 'offline'};
    const devices = [offline, other];
    const storage = new Map();
    const dialog = {close: () => { dialog.closed = true; }};
    const error = {hidden: true};
    let mapRenders = 0;
    const context = vm.createContext({
        canonicalDevices: () => devices,
        hiddenOfflineNodeKey: 'test-hidden-nodes',
        nodeRemovalTarget: offline.device_id,
        nodeRemovalDialog: dialog,
        nodeRemovalError: error,
        localStorage: {getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value)},
        mapInfoWindow: null, renderMap: () => { mapRenders++; },
        renderNodeStatus: () => {}, renderNodesView: () => {}, showToast: () => {},
        fetch: () => { throw new Error('Hiding an offline node must not contact the server'); },
    });
    ['deviceOnline', 'readHiddenOfflineNodes', 'saveHiddenOfflineNodes', 'lastNodeReport', 'deviceSlots',
        'submitNodeRemoval', 'restoreHiddenNodes'].forEach(name => include(context, name));
    context.hiddenOfflineNodes = context.readHiddenOfflineNodes();
    const submit = {preventDefault: () => {}};
    assert(!html.includes('nodeRemovalToken'), 'Confirmation must not ask for a credential');
    context.submitNodeRemoval(submit);
    assert.equal(dialog.closed, true);
    assert.equal(mapRenders, 1, 'Hiding refreshes the live map immediately');
    assert.equal(context.deviceSlots().map(device => device.device_id).join(','), other.device_id);
    assert.equal(devices.length, 2, 'Hiding must not discard the node record');

    context.hiddenOfflineNodes = context.readHiddenOfflineNodes();
    assert.equal(context.deviceSlots().length, 1, 'Reload preserves hidden state');
    offline.last_seen = '2026-11-29T00:00:00Z';
    assert.equal(context.deviceSlots().length, 2, 'A newer report makes the node visible');
    assert.equal(context.readHiddenOfflineNodes().size, 0);

    context.submitNodeRemoval(submit);
    context.restoreHiddenNodes();
    assert.equal(mapRenders, 3, 'Restoring refreshes the live map immediately');
    assert.equal(context.deviceSlots().length, 2, 'The user can restore hidden nodes');
    offline.status = 'online';
    context.submitNodeRemoval(submit);
    assert.equal(error.hidden, false, 'A node that came online during confirmation cannot be hidden');
    assert.equal(context.deviceSlots().length, 2);
}

async function clearDuringSnapshot(kind, hasStatus) {
    const h = harness(hasStatus ? clearedDevice : null);
    const request = kind === 'full' ? h.context.refreshSnapshot('periodic') : h.context.refreshDeviceSnapshot();
    assert.equal(h.pending.length, kind === 'full' ? 7 : 1);
    await h.context.clearFixedLocation();
    assertCleared(h, hasStatus);
    assert.equal(h.state.locationsVersion, 1, 'Every successful location clear invalidates in-flight snapshots');
    assert.equal(h.pending.length, kind === 'full' ? 7 : 1, 'Clear does not start a competing refresh');
    assert.equal(h.writes.length, 1);
    assert.equal(h.writes[0].url, '/device-locations/node_A01');
    assert.equal(h.writes[0].options.method, 'DELETE');

    // These replies were captured before DELETE committed and still contain the old position.
    h.pending.forEach(p => p.resolve(responseFor(p.url)));
    await request;
    assertCleared(h, hasStatus);
    assert.equal(h.state.devices.has('node_A02'), true, 'Discarding a stale reply must not erase unrelated current state');
    assert.equal(h.state.snapshotInFlight, false);
    assert.equal(h.context.deviceSnapshotPollInFlight, false, 'Discarded polls release their in-flight guard');
    assert(!h.toasts.some(text => text.includes('失敗')), 'Successful DELETE must not fall into its error path');

    // The guard is a race check, not a permanent refusal to update future snapshots.
    const count = h.pending.length;
    const next = h.context.refreshSnapshot('periodic');
    const newDevice = {device_id: 'node_A03', status: 'online'};
    h.pending.slice(count).forEach(p => p.resolve(responseFor(p.url, [newDevice], [])));
    await next;
    assert.equal(h.state.devices.has('node_A03'), true, 'A later current snapshot must be accepted');
    assert.equal(h.state.fixedLocations.size, 0);
}

(async () => {
    verifyLocalOfflineNodeHiding();
    const missed = harness();
    const eventTime = '2026-12-01T01:35:00Z';
    const reportedAt = Date.parse(eventTime);
    const event = {event_id:'missed-alert',timestamp:eventTime,classification:{model_label:'aircraft'}};
    missed.state.devices.set('node_A01',{device_id:'node_A01',status:'online',is_listening:true,last_event_id:event.event_id,last_event_at:eventTime});
    Object.assign(missed.context,{
        document:{hidden:false}, missedEventPollInFlight:false,
        deviceOnline:device => device.status==='online', parseTime:value => Date.parse(value)||null,
    });
    include(missed.context,'refreshMissedEvents');
    include(missed.context,'upsertEvent');
    await missed.context.refreshMissedEvents(reportedAt+30001);
    assert.equal(missed.pending.length,0,'An old node report must not cause event polling');
    const recovery = missed.context.refreshMissedEvents(reportedAt+4000);
    await missed.context.refreshMissedEvents(reportedAt+4000);
    assert.equal(missed.pending.length,1,'Only one recovery request runs at a time');
    assert.equal(missed.pending[0].url,'/events?limit=20');
    missed.pending[0].resolve({events:[event]});
    await recovery;
    assert.equal(missed.state.events[0].event_id,event.event_id,'Recover the event missed by WebSocket');
    await missed.context.refreshMissedEvents(reportedAt+5000);
    assert.equal(missed.pending.length,1,'An already received event does not trigger a recovery request');

    for (const kind of ['full', 'device']) {
        const h = harness();
        const request = kind === 'full' ? h.context.refreshSnapshot() : h.context.refreshDeviceSnapshot();
        const update = {device_id:'node_A01', detection_state:{active:false,sequence:12,received_at_ms:Date.now()}};
        h.context.handleWebSocketMessage({type:'node_live_update',node:update});
        h.pending.forEach(p=>p.resolve(responseFor(p.url,[{...oldDevice,detection_state:{active:true,sequence:11}}])));
        await request;
        assert.equal(h.state.devices.get('node_A01').detection_state.active,false,'An older snapshot must not revive a negative inference');
        assert.equal(h.state.devices.get('node_A01').detection_state.sequence,12);
        assert.equal(h.state.snapshotDeviceUpdates,null);
    }
    const websocket = harness();
    websocket.context.handleWebSocketMessage({type: 'device_location_updated', device_id: 'node_A01', device: null});
    assertCleared(websocket, false);
    assert.equal(websocket.state.locationsVersion, 1, 'Null WebSocket payload also invalidates old requests');
    assert.equal(websocket.state.devices.has('node_A02'), true);

    const removal = harness();
    removal.state.selectedNodeId = 'node_A01';
    const staleSnapshot = removal.context.refreshSnapshot();
    removal.context.handleWebSocketMessage({type: 'device_status_deleted', device_id: 'node_A01'});
    removal.pending.forEach(p => p.resolve(responseFor(p.url)));
    await staleSnapshot;
    assertCleared(removal, false);
    assert.equal(removal.state.selectedNodeId, null);
    assert.equal(removal.state.devices.has('node_A02'), true);

    for (const kind of ['full', 'device']) {
        for (const hasStatus of [false, true]) await clearDuringSnapshot(kind, hasStatus);
    }

    // A normal snapshot still replaces old saved positions when no local write raced it.
    const normal = harness();
    const current = normal.context.refreshSnapshot();
    const newFixed = {...fixed, latitude: 27, longitude: 123};
    normal.pending.forEach(p => p.resolve(responseFor(p.url, [oldDevice], [newFixed])));
    await current;
    assert.equal(normal.state.fixedLocations.get('node_A01').latitude, 27);

    let activeReplay = true;
    let clearCalls = 0;
    let legacyClearCalls = 0;
    const replay = vm.createContext({
        window: {DashboardOperationsUI: {clear: () => {clearCalls++; activeReplay = false;}}},
        state: {selectedTrackId: 'track-1'},
        clearTrackReplayObjects: () => {legacyClearCalls++;},
        renderTracksView: () => {}, renderMap: () => {},
    });
    include(replay, 'closeTrackReplay');
    replay.closeTrackReplay();
    assert.equal(clearCalls, 1, 'Close must delegate to the new history player cleanup');
    assert.equal(activeReplay, false);
    assert.equal(legacyClearCalls, 1, 'Legacy map replay overlays still get cleaned up');
    assert.equal(replay.state.selectedTrackId, null);

    console.log('Location synchronization: null-device DELETE/WS, both snapshot races, fresh refresh and replay-close cleanup passed');
})().catch(error => {console.error(error); process.exitCode = 1;});
